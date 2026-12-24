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
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused  # noqa: E402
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
    "res.device",
    "res.device.log",
    "certificate.certificate",
    "certificate.key",
    "l10n_mx_edi.certificate",
    "l10n_es_edi.certificate",
    "l10n_ar.afipws.connection",
    "l10n_eg_edi.thumb.drive",
    "account_edi_proxy_client.user",
    "account.online.link",
    "google.calendar.credentials",
    "microsoft.calendar.credentials",
    "calendar.provider.config",
    "mail.ice.server",
    "mail.partner.device",
    "mail.push",
    "mail.push.device",
    "whatsapp.account",
    "amazon.account",
    "change.password.own",
    "change.password.user",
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
    "model",
    [
        *("account.payment", "crm.ai.thing", "business.x", "iaps.x", "resource.resource"),
        *("account.online.account", "mail.mail", "mail.pushy", "google.x", "certificates.x"),
        *("calendar.event", "l10n_mx_edi.document", "whatsapp.message", "x.certificate"),
    ],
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
LOG, EVENT, TEAM = "x.log", "calendar.event", "crm.team"
SECRET = "TOPSECRET"
#: Leads and what belongs to them are open, partners and orders are not.
CHOSEN = {
    "area_crm": "delete",
    "area_files": "delete",
    "area_activities": "delete",
    "area_calendar": "delete",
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
    "shared_summary": taken("char", "shared_ids.summary"),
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
        "activity_ids": f("one2many", ACTIVITY, relation_field="res_id"),
        "shared_ids": f("many2many", ACTIVITY),
        "event_ids": f("one2many", EVENT, relation_field="opportunity_id"),
        "about": f("reference"),
        "team_id": f("many2one", TEAM),
        "props": f("properties", definition_record="team_id", definition_record_field="props_def"),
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
    TEAM: {**COMMON, "props_def": f("properties_definition")},
    EVENT: {
        **COMMON,
        "res_model_id": f("many2one", MODELS),
        "res_model": taken("char", "res_model_id.model", store=True, readonly=True),
        "res_id": f("many2one_reference"),
        "opportunity_id": f("many2one", LEAD),
        "part_ids": f("one2many", EVENT, relation_field="recurrence_id"),
        "recurrence_id": f("many2one", EVENT),
    },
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
PROPERTIES = [
    {"name": "partner", "string": "Partner", "type": "many2one", "comodel": PARTNER},
    {"name": "partners", "string": "Partners", "type": "many2many", "comodel": PARTNER},
    {"name": "stage", "string": "Stage", "type": "many2one", "comodel": STAGE},
]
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
            "about": f"{PARTNER},4",
            "team_id": [7, "Sales"],
            "props": [
                PROPERTIES[0] | {"value": [4, SECRET]},
                PROPERTIES[1] | {"value": [[4, SECRET]]},
                PROPERTIES[2] | {"value": [5, "New"]},
            ],
            "props.partner": [4, SECRET],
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
            TEAM: {7: {"id": 7, "name": "Sales", "props_def": PROPERTIES}},
            EVENT: {
                i: {"id": i, "name": f"event {i}", "res_model": owner, "res_id": 4 if owner else 0}
                for i, owner in ((OPEN_ROW, LEAD), (CLOSED_ROW, PARTNER), (FREE_ROW, False))
            },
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
        keys = [tuple(tuple(v) if isinstance(v, list) else v for v in key) for key in keys]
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
        closed |= {"order_called", "order_labels", "shared_summary"}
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


# ---- writes that land in another model ---------------------------------------

USER, APPLICANT = "res.users", "hr.applicant"
UNFOLLOWED = {
    "to_nowhere": taken("char", "gone_id.code"),
    "to_no_field": taken("char", "stage_id.gone"),
    "through_text": taken("char", "name.code"),
    "in_a_circle": taken("char", "circle"),
    "circle": taken("char", "in_a_circle"),
    "through_closed": taken("char", "partner_id.stage_id.code"),
}


def _ways(model: str, values: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Every tool that takes values, each with a good record before the bad."""
    good = {"lead_id": 1, "product_tmpl_id": 1} if model == VARIANT else {"name": "y"}
    updates = [{"id": 1, "values": good}, {"id": 2, "values": values}]
    return [
        ("create_record", {"model": model, "values": values}),
        ("create_records", {"model": model, "records": [good, values]}),
        ("update_record", {"model": model, "record_id": 1, "values": values}),
        ("update_records", {"model": model, "record_ids": [1, 2], "values": values}),
        ("update_records", {"model": model, "updates": updates}),
    ]


def _with_rows(odoo: Odoo, *models: str) -> None:
    for model in models:
        odoo.tables.rows[model] = {i: {"id": i, "name": f"row {i}"} for i in (1, 2, 8)}


def _with_variants(odoo: Odoo) -> None:
    """A list of variants at the lead, and one at the template."""
    fields = odoo.tables.fields
    fields[LEAD]["variant_ids"] = f("one2many", VARIANT, relation_field="lead_id")
    fields[LEAD]["variant_tag_ids"] = f("many2many", VARIANT)
    fields[VARIANT]["lead_id"] = f("many2one", LEAD)
    fields[TEMPLATE]["variant_ids"] = f("one2many", VARIANT, relation_field="product_tmpl_id")
    fields[TEMPLATE]["other_ids"] = f("one2many", VARIANT, relation_field="other_id")
    fields[VARIANT]["other_id"] = f("many2one", TEMPLATE)
    _with_rows(odoo, LEAD, VARIANT, TEMPLATE)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, "read", "write"])
async def test_a_related_field_needs_write_where_it_is_stored(
    odoo: Odoo, level: str | None
) -> None:
    _with_variants(odoo)
    price = {"product_tmpl_id": 1, "list_price": 5.0}
    nested: list[dict[str, Any]] = [
        {field: [command]}
        for field in ("variant_ids", "variant_tag_ids")
        for command in ([0, 0, price], [1, 8, {"list_price": 5.0}])
    ]
    ways = _ways(VARIANT, price) + [way for values in nested for way in _ways(LEAD, values)]
    async with _bridge(odoo, **{TEMPLATE: level}) as bridge:
        for tool, given in ways:
            if level == "write":
                await _result(bridge, tool, **given)
                continue
            text = await _refusal(bridge, tool, **given)
            for part in ("list_price is stored in", f"'{TEMPLATE}'", WHERE):
                assert part in text, (tool, given)
    # `updates` are two requests.
    assert len(odoo.changes) == (len(ways) + len(ways) // 5 if level == "write" else 0)


@pytest.mark.asyncio
async def test_a_related_field_is_followed_to_the_end(odoo: Odoo) -> None:
    """Over two links, and from a related field to the one behind it."""
    fields = odoo.tables.fields
    fields[LEAD] |= {
        "far": taken("char", "stage_id.team_id.name"),
        "again": taken("char", "stage_id.team_name"),
        "own_again": taken("char", "far"),
    }
    fields[STAGE] |= {
        "team_id": f("many2one", TEAM),
        "team_name": taken("char", "team_id.name"),
    }
    _with_rows(odoo, LEAD)
    names = ("far", "again", "own_again")
    # The stage may be changed here, and the team only read.
    async with _bridge(odoo, **{STAGE: "write"}) as bridge:
        for name in names:
            for tool, given in _ways(LEAD, {name: "x"}):
                text = await _refusal(bridge, tool, **given)
                assert name in text
                assert f"stored in '{TEAM}'" in text
                assert WHERE in text
    assert odoo.changes == []
    # Nothing is stored in the stage, so it need only be readable.
    async with _bridge(odoo, **{TEAM: "write"}) as bridge:
        for name in names:
            await _result(bridge, "update_record", model=LEAD, record_id=1, values={name: "x"})
        assert len(odoo.changes) == len(names)
        text = await _refusal(
            bridge, "update_record", model=LEAD, record_id=1, values={"stage_code": "x"}
        )
        assert f"stored in '{STAGE}'" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("store", [True, None])
async def test_a_copy_kept_on_the_way_needs_write_as_well(odoo: Odoo, store: bool | None) -> None:
    """Odoo writes the column of the stage along with the name of the team."""
    fields = odoo.tables.fields
    fields[LEAD]["again"] = taken("char", "stage_id.team_name")
    fields[LEAD]["own_again"] = taken("char", "again", store=True)
    fields[STAGE]["team_id"] = f("many2one", TEAM)
    fields[STAGE]["team_name"] = taken("char", "team_id.name", store=store)
    if store is None:
        del fields[STAGE]["team_name"]["store"]
    _with_rows(odoo, LEAD)
    for levels, closed in (({TEAM: "write"}, STAGE), ({STAGE: "write"}, TEAM)):
        async with _bridge(odoo, **levels) as bridge:
            for name in ("again", "own_again"):
                for tool, given in _ways(LEAD, {name: "x"}):
                    text = await _refusal(bridge, tool, **given)
                    for part in (name, f"stored in '{closed}'", WHERE):
                        assert part in text
    assert odoo.changes == []
    async with _bridge(odoo, **{STAGE: "write", TEAM: "write"}) as bridge:
        await _result(bridge, "update_record", model=LEAD, record_id=1, values={"own_again": "x"})


@pytest.mark.asyncio
async def test_a_copy_kept_in_the_row_of_another_record_is_refused(odoo: Odoo) -> None:
    fields = odoo.tables.fields
    fields[LEAD]["activity_team"] = taken("char", "activity_ids.team_name")
    fields[ACTIVITY]["team_id"] = f("many2one", TEAM)
    fields[ACTIVITY]["team_name"] = taken("char", "team_id.name", store=True)
    async with _bridge(odoo, **{TEAM: "write"}) as bridge:
        for tool, given in _ways(LEAD, {"activity_team": "x"}):
            assert f"stored in '{ACTIVITY}'" in await _refusal(bridge, tool, **given)
        assert odoo.changes == []
        # Written on the activity itself, whose owner is looked at.
        values = {"team_name": "x"}
        await _result(bridge, "update_record", model=ACTIVITY, record_id=OPEN_ROW, values=values)
        await _refusal(bridge, "update_record", model=ACTIVITY, record_id=CLOSED_ROW, values=values)
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name", UNFOLLOWED)
async def test_a_path_that_cannot_be_followed_is_refused(
    odoo: Odoo, bridge: Any, name: str
) -> None:
    odoo.tables.fields[LEAD] |= UNFOLLOWED
    for tool, given in _ways(LEAD, {name: "x"}):
        text = await _refusal(bridge, tool, **given)
        assert name in text
        assert WHERE in text
    assert odoo.changes == []
    assert PARTNER not in {call.model for call in odoo.calls}


@pytest.mark.asyncio
async def test_a_model_odoo_does_not_describe_is_not_written_through(odoo: Odoo) -> None:
    """Open here, but the login has no right to it in Odoo."""
    run = odoo.run

    def refusing(call: Call) -> Any:
        if call.model == STAGE:
            raise Raised("odoo.exceptions.AccessError", "no")
        return run(call)

    odoo.run = refusing
    async with _bridge(odoo, **{STAGE: "write"}) as bridge:
        text = await _refusal(
            bridge, "update_record", model=LEAD, record_id=1, values={"stage_code": "x"}
        )
    assert "stage_code" in text
    assert f"does not show the fields of '{STAGE}'" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_refused_login_is_told_as_such(odoo: Odoo) -> None:
    """Not as a field that cannot be followed."""
    async with _bridge(odoo, **{STAGE: "write"}) as bridge:
        backend = bridge.backend()
        call = backend.call

        async def refusing(model: str, *args: Any, **kwargs: Any) -> Any:
            if model == STAGE:
                raise OdooLoginRefused()
            return await call(model, *args, **kwargs)

        backend.call = refusing
        text = await _refusal(
            bridge, "update_record", model=LEAD, record_id=1, values={"stage_code": "x"}
        )
    assert text.endswith(OdooLoginRefused.default_message)
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, "read", "write"])
async def test_a_variant_without_a_template_creates_one(odoo: Odoo, level: str | None) -> None:
    _with_variants(odoo)
    new: dict[str, Any] = {"lead_id": 1}
    makes_one: list[tuple[str, dict[str, Any]]] = [
        ("create_record", {"model": VARIANT, "values": new}),
        ("create_record", {"model": VARIANT, "values": {**new, "product_tmpl_id": False}}),
        ("create_records", {"model": VARIANT, "records": [{**new, "product_tmpl_id": 1}, new]}),
        ("create_record", {"model": LEAD, "values": {"variant_ids": [[0, 0, {}]]}}),
        (
            "update_record",
            {"model": LEAD, "record_id": 1, "values": {"variant_tag_ids": [[0, 0, new]]}},
        ),
    ]
    async with _bridge(odoo, **{TEMPLATE: level}) as bridge:
        for tool, given in makes_one:
            if level == "write":
                await _result(bridge, tool, **given)
                continue
            text = await _refusal(bridge, tool, **given)
            for part in ("product_tmpl_id", f"would create {TEMPLATE} records", WHERE):
                assert part in text, (tool, given)
        assert len(odoo.changes) == (len(makes_one) if level == "write" else 0)
        named = {**new, "product_tmpl_id": 1}
        await _result(bridge, "create_record", model=VARIANT, values=named)
        await _result(bridge, "update_record", model=VARIANT, record_id=1, values=new)


def _deny(bridge: Any, model: str, operation: str) -> None:
    """Takes one operation out, which no level of the list does by itself."""
    backend = bridge.backend()
    check = backend._check

    def denying(asked: str, wanted: str) -> None:
        if (asked, wanted) == (model, operation):
            raise OdooAccessDenied(f"Access denied: no {operation} on '{model}'.")
        check(asked, wanted)

    backend._check = denying


@pytest.mark.asyncio
async def test_creating_and_changing_the_template_are_told_apart(odoo: Odoo) -> None:
    _with_variants(odoo)
    new = {"model": VARIANT, "values": {"lead_id": 1}}
    priced = {"list_price": 5.0}
    in_list = {"variant_ids": [[0, 0, priced]]}
    in_other_list = {"other_ids": [[0, 0, {}]]}
    async with _bridge(odoo, **{TEMPLATE: "write"}) as bridge:
        _deny(bridge, TEMPLATE, "create")
        text = await _refusal(bridge, "create_record", **new)
        assert "no create" in text
        template = {"model": TEMPLATE, "record_id": 1}
        assert "no create" in await _refusal(
            bridge, "update_record", **template, values=in_other_list
        )
        assert odoo.changes == []
        # Odoo sets the link to the template with the list.
        await _result(bridge, "update_record", **template, values=in_list)
        named = {"product_tmpl_id": 1, **priced}
        await _result(bridge, "create_record", model=VARIANT, values=named)
    async with _bridge(odoo, **{TEMPLATE: "write"}) as bridge:
        _deny(bridge, TEMPLATE, "write")
        await _result(bridge, "create_record", **new)
        # A default saved in Odoo could still name a template that exists.
        for values in (priced, named):
            text = await _refusal(bridge, "create_record", model=VARIANT, values=values)
            assert "no write" in text
        assert len(odoo.changes) == 3


@pytest.mark.asyncio
async def test_without_the_link_it_cannot_be_told_what_is_created(odoo: Odoo) -> None:
    _with_variants(odoo)
    del odoo.tables.fields[VARIANT]["product_tmpl_id"]
    async with _bridge(odoo, **{TEMPLATE: "write"}) as bridge:
        text = await _refusal(bridge, "create_record", model=VARIANT, values={"lead_id": 1})
    assert "product_tmpl_id" in text
    assert WHERE in text
    assert odoo.changes == []


MOVE, PAYMENT, BANK_LINE = "account.move", "account.payment", "account.bank.statement.line"


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, "read", "write"])
@pytest.mark.parametrize(
    ("model", "required", "makes_one"),
    [
        (BANK_LINE, True, True),
        (BANK_LINE, False, True),
        (PAYMENT, True, True),
        (PAYMENT, False, False),
    ],
)
async def test_some_records_make_a_journal_entry_along(
    odoo: Odoo, model: str, required: bool, makes_one: bool, level: str | None
) -> None:
    """A payment of a newer Odoo does not: its link to the entry is optional."""
    link = f("many2one", MOVE, required=required)
    odoo.tables.fields[model] = {**COMMON, "move_id": link}
    odoo.tables.fields[MOVE] = dict(COMMON)
    _with_rows(odoo, model)
    async with _bridge(odoo, **{model: "write", MOVE: level}) as bridge:
        for values in ({"name": "x"}, {"name": "x", "move_id": False}):
            given = {"model": model, "values": values}
            if makes_one and level != "write":
                text = await _refusal(bridge, "create_record", **given)
                for part in ("move_id", f"would create {MOVE} records", WHERE):
                    assert part in text
                assert odoo.changes == []
            else:
                await _result(bridge, "create_record", **given)
        await _result(bridge, "create_record", model=model, values={"name": "x", "move_id": 1})
        await _result(bridge, "update_record", model=model, record_id=1, values={"name": "x"})


@pytest.mark.asyncio
async def test_a_user_makes_a_contact_as_well(odoo: Odoo) -> None:
    """Users can only be read, so this is about a list that says otherwise."""
    _with_rows(odoo, USER)
    async with _bridge(odoo) as bridge:
        backend = bridge.backend()
        check = backend._check
        backend._check = lambda model, wanted: None if model == USER else check(model, wanted)
        for values in ({"login": "x"}, {"login": "x", "partner_id": 4, "email": "x"}):
            text = await _refusal(bridge, "create_record", model=USER, values=values)
            assert f"'{PARTNER}'" in text
            assert WHERE in text
        text = await _refusal(
            bridge, "update_record", model=USER, record_id=1, values={"email": "x"}
        )
        assert f"stored in '{PARTNER}'" in text
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("files", ["delete", None])
async def test_a_file_is_not_written_through_a_link(odoo: Odoo, files: str | None) -> None:
    fields = odoo.tables.fields
    fields[LEAD] |= {
        "file_data": taken("binary", "file_id.datas"),
        "file_again": taken("char", "stage_id.file_name"),
    }
    fields[STAGE] |= {
        "file_id": f("many2one", ATTACHMENT),
        "file_name": taken("char", "file_id.name"),
    }
    async with _bridge(odoo, area_files=files) as bridge:
        for name in ("file_data", "file_again"):
            for tool, given in _ways(LEAD, {name: "eA=="}):
                text = await _refusal(bridge, tool, **given)
                for part in (name, f"'{ATTACHMENT}'", "upload_attachment", WHERE):
                    assert part in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_rows_of_other_records_are_not_written_through_a_link(
    odoo: Odoo, bridge: Any
) -> None:
    """Whose the activity or the event is, was not looked at."""
    odoo.tables.fields[LEAD] |= {
        "activity_summary": taken("char", "activity_ids.summary"),
        "event_id": f("many2one", EVENT),
        "event_name": taken("char", "event_id.name"),
        "event_res_id": taken("many2one_reference", "event_id.res_id"),
        "event_model_id": taken("many2one", "event_id.res_model_id", MODELS),
        "event_model": taken("char", "event_id.res_model"),
    }
    for name, value, model in (
        ("activity_summary", "x", ACTIVITY),
        ("event_res_id", 4, EVENT),
        ("event_model_id", MODEL_IDS[PARTNER], EVENT),
        ("event_model", PARTNER, EVENT),  # it keeps a copy
    ):
        for tool, given in _ways(LEAD, {name: value}):
            text = await _refusal(bridge, tool, **given)
            for part in (name, f"stored in '{model}'", WHERE):
                assert part in text
    assert odoo.changes == []
    # An event is a record of its own in everything else.
    await _result(bridge, "update_record", model=LEAD, record_id=1, values={"event_name": "x"})


@pytest.mark.asyncio
async def test_the_model_an_activity_names_is_checked_as_the_owner(odoo: Odoo, bridge: Any) -> None:
    """Its name is taken from `ir.model`, but nothing is written there."""
    values = {"summary": "x", "res_model_id": MODEL_IDS[LEAD], "res_model": LEAD, "res_id": 1}
    await _result(bridge, "create_record", model=ACTIVITY, values=values)
    assert len(odoo.changes) == 1
    values |= {"res_model_id": MODEL_IDS[PARTNER], "res_model": PARTNER}
    assert f"'{PARTNER}'" in await _refusal(bridge, "create_record", model=ACTIVITY, values=values)


@pytest.mark.asyncio
async def test_the_owner_of_a_file_is_not_changed_through_its_document(odoo: Odoo) -> None:
    """The same name of an owner, but stored in the file."""
    document = "product.document"
    odoo.tables.fields[document] = {
        **COMMON,
        "ir_attachment_id": f("many2one", ATTACHMENT),
        "res_model": taken("char", "ir_attachment_id.res_model"),
        "res_id": taken("many2one_reference", "ir_attachment_id.res_id"),
    }
    async with _bridge(odoo, **{document: "write"}) as bridge:
        for values in ({"res_model": LEAD, "ir_attachment_id": 1}, {"res_id": 1}):
            text = await _refusal(bridge, "create_record", model=document, values=values)
            assert "upload_attachment" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_the_link_of_a_list_may_be_stored_elsewhere(odoo: Odoo) -> None:
    """Whatever a list takes in or lets go gets its link written."""
    line = "x.line"
    odoo.tables.fields[LEAD]["line_ids"] = f("one2many", line, relation_field="lead_id")
    odoo.tables.fields[line] = {
        **COMMON,
        "stage_id": f("many2one", STAGE),
        "lead_id": taken("many2one", "stage_id.lead_id", LEAD, store=True),
    }
    odoo.tables.fields[STAGE]["lead_id"] = f("many2one", LEAD)
    _with_rows(odoo, line)
    lead = {"model": LEAD, "record_id": 1}
    writing = ([0, 0, {"name": "x"}], [4, 1], [6, 0, [1]], [3, 1], [5])
    async with _bridge(odoo, **{line: "delete"}) as bridge:
        for command in writing:
            text = await _refusal(bridge, "update_record", **lead, values={"line_ids": [command]})
            for part in ("lead_id", f"stored in '{STAGE}'", WHERE):
                assert part in text
        assert odoo.changes == []
        for command in ([1, 1, {"name": "x"}], [2, 1]):
            await _result(bridge, "update_record", **lead, values={"line_ids": [command]})
    # A read-only one stays in the line itself, if it is stored there.
    odoo.tables.fields[line]["lead_id"]["readonly"] = True
    async with _bridge(odoo, **{line: "delete"}) as bridge:
        for command in writing:
            await _result(bridge, "update_record", **lead, values={"line_ids": [command]})
    odoo.tables.fields[line]["lead_id"]["store"] = False
    sent = len(odoo.changes)
    async with _bridge(odoo, **{line: "delete"}) as bridge:
        for command in writing:
            await _refusal(bridge, "update_record", **lead, values={"line_ids": [command]})
    assert len(odoo.changes) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["field", "name"])
async def test_a_list_whose_link_cannot_be_seen_is_not_changed(odoo: Odoo, missing: str) -> None:
    line = "x.line"
    inverse = {"relation_field": "lead_id"} if missing == "field" else {}
    odoo.tables.fields[LEAD]["line_ids"] = f("one2many", line, **inverse)
    odoo.tables.fields[line] = dict(COMMON)
    _with_rows(odoo, line)
    lead = {"model": LEAD, "record_id": 1}
    async with _bridge(odoo, **{line: "delete"}) as bridge:
        for command in ([0, 0, {"name": "x"}], [4, 1], [6, 0, [1]], [3, 1], [5]):
            text = await _refusal(bridge, "update_record", **lead, values={"line_ids": [command]})
            for part in ("line_ids", f"'{line}'", WHERE):
                assert part in text
        assert odoo.changes == []
        for command in ([1, 1, {"name": "x"}], [2, 1]):
            await _result(bridge, "update_record", **lead, values={"line_ids": [command]})


@pytest.mark.asyncio
async def test_the_link_of_a_related_list_is_that_of_the_original(odoo: Odoo) -> None:
    """Odoo names the link only for the list the related one comes from."""
    line = "x.line"
    fields = odoo.tables.fields
    fields[LEAD]["stage_line_ids"] = taken("one2many", "stage_id.line_ids", line)
    fields[STAGE]["line_ids"] = f("one2many", line, relation_field="stage_id")
    fields[line] = {**COMMON, "stage_id": f("many2one", STAGE)}
    _with_rows(odoo, line)
    new = {"stage_line_ids": [[0, 0, {"name": "x"}]]}
    given = {"model": LEAD, "record_id": 1, "values": new}
    levels = {line: "delete", STAGE: "write"}
    async with _bridge(odoo, **levels) as bridge:
        await _result(bridge, "update_record", **given)
    del fields[STAGE]["line_ids"]["relation_field"]
    async with _bridge(odoo, **levels) as bridge:
        assert WHERE in await _refusal(bridge, "update_record", **given)
    fields[STAGE]["line_ids"]["relation_field"] = "stage_id"
    fields[line]["stage_id"] = taken("many2one", "team_id.stage_id", STAGE)
    fields[line]["team_id"] = f("many2one", TEAM)
    fields[TEAM]["stage_id"] = f("many2one", STAGE)
    async with _bridge(odoo, **levels) as bridge:
        assert f"stored in '{TEAM}'" in await _refusal(bridge, "update_record", **given)
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, "read", "write"])
@pytest.mark.parametrize(("link", "model"), [("opportunity_id", LEAD), ("applicant_id", APPLICANT)])
async def test_a_meeting_is_logged_on_the_record_it_is_for(
    odoo: Odoo, link: str, model: str, level: str | None
) -> None:
    fields = odoo.tables.fields
    fields[APPLICANT] = dict(COMMON)
    fields[EVENT]["applicant_id"] = f("many2one", APPLICANT)
    fields[LOG] = {
        **COMMON,
        "event_id": f("many2one", EVENT),
        "for_id": taken("many2one", f"event_id.{link}", model),
        "event_ids": f("many2many", EVENT),
    }
    _with_rows(odoo, EVENT, LOG)
    values = {"name": "x", link: 1}
    ways = _ways(EVENT, values)
    ways += _ways(LOG, {"for_id": 1})
    ways += _ways(LOG, {"event_ids": [[0, 0, values]]})
    ways += _ways(LOG, {"event_ids": [[1, 1, values]]})
    async with _bridge(odoo, **{"area_crm": None, model: level, LOG: "write"}) as bridge:
        for tool, given in ways:
            if level == "write":
                await _result(bridge, tool, **given)
                continue
            text = await _refusal(bridge, tool, **given)
            for part in (f"'{model}'", WHERE):
                assert part in text, (tool, given)
        assert bool(odoo.changes) is (level == "write")
        # Without one, nothing is logged.
        for values in ({"name": "x"}, {link: False}):
            await _result(bridge, "update_record", model=EVENT, record_id=1, values=values)


@pytest.mark.asyncio
async def test_other_links_to_a_closed_model_can_be_set(odoo: Odoo, bridge: Any) -> None:
    await _result(bridge, "update_record", model=LEAD, record_id=1, values={"partner_id": 4})
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
async def test_a_write_without_related_fields_asks_no_more(odoo: Odoo, bridge: Any) -> None:
    odoo.tables.fields[LEAD]["part_ids"] = f("one2many", LEAD, relation_field="lead_id")
    odoo.tables.fields[LEAD]["lead_id"] = f("many2one", LEAD)
    values = {"name": "x", "partner_id": 4, "part_ids": [[0, 0, {"name": "y"}], [4, 1]]}
    await _result(bridge, "update_record", model=LEAD, record_id=1, values=values)
    described = [call.model for call in odoo.calls if call.method == "fields_get"]
    assert described == [LEAD]


@pytest.mark.asyncio
async def test_get_fields_promises_no_more_than_a_write_can_do(odoo: Odoo) -> None:
    async def readonly(**changes: str | None) -> dict[str, Any]:
        async with _bridge(odoo, **changes) as bridge:
            listed = await _result(bridge, "get_fields", model=LEAD)
            named = await _result(
                bridge, "get_fields", model=LEAD, field_names=["stage_code"], attributes=["string"]
            )
            assert named["fields"][0]["readonly"] is None  # not asked for
            asked = ["readonly", "help"]
            named = await _result(
                bridge, "get_fields", model=LEAD, field_names=["stage_code"], attributes=asked
            )
            found = {row["name"]: row["readonly"] for row in listed["fields"]}
            assert "Can be emptied" not in listed["note"]  # read-only says it all
            assert named["fields"][0]["readonly"] is found["stage_code"]
            text = await _text(bridge, f"odoo://{LEAD}/fields")
            _, _, entry = text.partition("\nstage_code:\n")
            assert f"Readonly: {found['stage_code']}" in entry.partition("\n\n")[0]
        return found

    found = await readonly()
    assert {n: found[n] for n in ("name", "stage_id", "stage_code", "partner_called")} == {
        "name": False,
        "stage_id": False,
        "stage_code": True,
        "partner_called": True,
    }
    found = await readonly(**{STAGE: "write"})
    assert (found["stage_code"], found["partner_called"]) == (False, True)


@pytest.mark.asyncio
async def test_get_fields_tells_which_links_can_only_be_emptied(odoo: Odoo) -> None:
    for level in (None, "read", "write"):
        async with _bridge(odoo, area_crm=None, **{LEAD: level}) as bridge:
            for names in (None, ["opportunity_id"], ["name"]):
                listed = await _result(bridge, "get_fields", model=EVENT, field_names=names)
                rows = {row["name"]: row for row in listed["fields"]}
                note = listed["note"] or ""
                if names == ["name"] or level == "write":
                    assert "opportunity_id" not in note
                else:
                    assert "opportunity_id" in note
                    assert f"'{LEAD}'" in note
                    assert WHERE in note
                    assert rows["opportunity_id"]["readonly"] is False


# ---- events, which only point at a record -------------------------------------

LEAD_ID, PARTNER_ID = MODEL_IDS[LEAD], MODEL_IDS[PARTNER]
TO_PARTNER: list[dict[str, Any]] = [
    {"res_model": PARTNER, "res_id": 4},
    {"res_model_id": PARTNER_ID, "res_id": 4},
    {"res_model_id": PARTNER_ID},
    {"res_model": PARTNER},
]


@pytest.mark.asyncio
async def test_events_are_records_of_their_own(odoo: Odoo, bridge: Any) -> None:
    """Whatever they point at, they are shown and can be changed."""
    found = await _result(bridge, "search_records", model=EVENT, fields=["name", "res_model"])
    assert [row["id"] for row in found["records"]] == [OPEN_ROW, CLOSED_ROW, FREE_ROW]
    event = {"model": EVENT, "record_id": CLOSED_ROW}
    await _result(bridge, "get_record", **event)
    await _result(bridge, "update_record", **event, values={"name": "x"})
    await _result(bridge, "delete_record", **event)
    assert len(odoo.changes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", TO_PARTNER)
async def test_no_event_is_put_on_a_record_of_a_closed_model(
    odoo: Odoo, bridge: Any, owner: dict[str, Any]
) -> None:
    """Odoo would add an activity to that record."""
    values = {"name": "x", **owner}
    good = {"name": "y"}
    for tool, model, given in (
        ("create_record", EVENT, {"values": values}),
        ("create_records", EVENT, {"records": [good, values]}),
        ("update_record", EVENT, {"record_id": FREE_ROW, "values": values}),
        ("update_records", EVENT, {"record_ids": [OPEN_ROW, FREE_ROW], "values": values}),
        (
            "update_records",
            EVENT,
            {"updates": [{"id": 1, "values": good}, {"id": 3, "values": values}]},
        ),
        ("create_record", LEAD, {"values": {"event_ids": [[0, 0, values]]}}),
        ("update_record", LEAD, {"record_id": 1, "values": {"event_ids": [[0, 0, values]]}}),
        ("update_record", LEAD, {"record_id": 1, "values": {"event_ids": [[1, 3, values]]}}),
        (
            "create_record",
            LEAD,
            {"values": {"event_ids": [[0, 0, {"part_ids": [[0, 0, values]]}]]}},
        ),
    ):
        text = await _refusal(bridge, tool, model=model, **given)
        assert f"'{PARTNER}'" in text, (tool, given)
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_half_an_owner_is_put_together_with_what_is_stored(odoo: Odoo, bridge: Any) -> None:
    on_partner = {"model": EVENT, "record_id": CLOSED_ROW}
    for values in (
        {"res_id": 5},
        {"res_id": False},
        {"res_model": False},
        {"res_model_id": False, "res_id": False},
        {"res_model_id": LEAD_ID, "res_id": 1},
    ):
        for tool, given in (
            ("update_record", {**on_partner, "values": values}),
            (
                "update_records",
                {"model": EVENT, "record_ids": [OPEN_ROW, CLOSED_ROW], "values": values},
            ),
            (
                "update_record",
                {"model": LEAD, "record_id": 1, "values": {"event_ids": [[1, 2, values]]}},
            ),
        ):
            text = await _refusal(bridge, tool, **given)
            assert f"'{PARTNER}'" in text, (tool, given)
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_an_owner_that_cannot_be_told_is_refused(odoo: Odoo, bridge: Any) -> None:
    # A default saved in Odoo could name the model.
    text = await _refusal(bridge, "create_record", model=EVENT, values={"res_id": 4})
    assert "res_id" in text
    nested = {"event_ids": [[1, 99, {"res_id": 4}]]}
    text = await _refusal(bridge, "update_record", model=LEAD, record_id=1, values=nested)
    assert "99" in text
    del odoo.tables.fields[EVENT]["res_model"]
    async with _bridge(odoo) as fresh:
        given = {"model": EVENT, "record_id": 1}
        for values in ({"res_id": 4}, {"res_model_id": LEAD_ID}):
            await _refusal(fresh, "update_record", **given, values=values)
        await _refusal(fresh, "create_record", model=EVENT, values={"res_model_id": PARTNER_ID})
        assert odoo.changes == []
        await _result(fresh, "create_record", model=EVENT, values={"res_model_id": LEAD_ID})


@pytest.mark.asyncio
async def test_a_list_of_events_by_their_owner_takes_none_from_others(
    odoo: Odoo, bridge: Any
) -> None:
    """Such a list sets only the id, whatever model the event names."""
    odoo.tables.fields[LEAD]["own_event_ids"] = f("one2many", EVENT, relation_field="res_id")
    lead = {"model": LEAD, "record_id": 1}
    for command in ([4, CLOSED_ROW], [3, CLOSED_ROW], [5], [6, 0, [OPEN_ROW]]):
        await _refusal(bridge, "update_record", **lead, values={"own_event_ids": [command]})
    assert odoo.changes == []
    for name, command in (("own_event_ids", [4, OPEN_ROW]), ("event_ids", [3, CLOSED_ROW])):
        await _result(bridge, "update_record", **lead, values={name: [command]})


@pytest.mark.asyncio
async def test_events_on_open_records_can_be_written(odoo: Odoo, bridge: Any) -> None:
    owner = {"res_model_id": LEAD_ID, "res_id": 1}
    await _result(bridge, "create_record", model=EVENT, values={"name": "x", **owner})
    for values in (owner, {"res_id": 1}, {"res_model_id": False, "res_id": False}):
        await _result(bridge, "update_record", model=EVENT, record_id=OPEN_ROW, values=values)
    await _result(bridge, "update_record", model=EVENT, record_id=FREE_ROW, values=owner)
    assert len(odoo.changes) == 5
    async with _bridge(odoo, area_crm="read") as reading:
        text = await _refusal(reading, "create_record", model=EVENT, values=owner)
        assert f"'{LEAD}'" in text
    assert len(odoo.changes) == 5


@pytest.mark.asyncio
async def test_an_event_is_not_put_on_what_belongs_to_a_closed_model(
    odoo: Odoo, bridge: Any
) -> None:
    values = {"res_model": ACTIVITY, "res_id": CLOSED_ROW}
    text = await _refusal(bridge, "create_record", model=EVENT, values=values)
    assert f"'{PARTNER}'" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_no_page_is_made_for_a_closed_model(odoo: Odoo) -> None:
    """The other model of that kind: it puts records on the website."""
    page = "website.controller.page"
    odoo.tables.fields[page] = {
        **COMMON,
        "model_id": f("many2one", MODELS),
        "model_name": taken("char", "model_id.model"),
    }
    odoo.tables.rows[page] = {1: {"id": 1, "name": "p", "model_name": PARTNER}}
    async with _bridge(odoo, **{page: "write"}) as bridge:
        for tool, given in (
            ("create_record", {"values": {"model_id": PARTNER_ID}}),
            ("update_record", {"record_id": 1, "values": {"model_id": LEAD_ID}}),
        ):
            assert f"'{PARTNER}'" in await _refusal(bridge, tool, model=page, **given)
        assert odoo.changes == []
        await _result(bridge, "create_record", model=page, values={"model_id": LEAD_ID})
        await _result(bridge, "update_record", model=page, record_id=1, values={"name": "x"})


# ---- properties and references -----------------------------------------------


@pytest.mark.asyncio
async def test_properties_do_not_show_a_closed_model(odoo: Odoo, bridge: Any) -> None:
    lead = {"model": LEAD, "record_id": 1}
    record = (await _result(bridge, "get_record", **lead, fields=["props"]))["record"]
    assert [entry["value"] for entry in record["props"]] == [4, [4], [5, "New"]]
    await _result(bridge, "search_records", model=LEAD, fields=["props"])
    await _result(bridge, "get_record", model=TEAM, record_id=7, fields=["props_def"])
    await _text(bridge, f"odoo://{LEAD}/record/1")
    groups = await _result(bridge, "aggregate_records", model=LEAD, groupby=["props.partner"])
    assert groups["groups"][0]["props.partner"] == 4
    for query in (
        {"domain": [["props.partner", "=", 4]]},
        {"domain": [["props.partners", "ilike", "x"]]},
        {"order": "props.partner"},
    ):
        text = await _refusal(bridge, "search_records", model=LEAD, **query)
        assert f"'{PARTNER}'" in text
        assert WHERE in text


@pytest.mark.asyncio
async def test_properties_do_not_link_to_a_closed_model(odoo: Odoo, bridge: Any) -> None:
    kept = {"partner": 4, "partners": [4], "stage": 5}
    for changed in ({"partner": 5}, {"partners": [4, 5]}):
        props = {"props": kept | changed}
        for tool, given in (
            ("update_record", {"record_id": 1, "values": props}),
            ("create_record", {"values": {"team_id": 7, **props}}),
        ):
            text = await _refusal(bridge, tool, model=LEAD, **given)
            assert f"'{PARTNER}'" in text
    assert odoo.changes == []
    values = {"props": kept | {"stage": 6}}
    await _result(bridge, "update_record", model=LEAD, record_id=1, values=values)
    async with _bridge(odoo, **{TEAM: "none"}) as without_team:
        text = await _refusal(
            without_team, "search_records", model=LEAD, domain=[["props.stage", "=", 5]]
        )
        assert f"'{TEAM}'" in text


@pytest.mark.asyncio
async def test_a_reference_shows_only_where_it_leads(odoo: Odoo, bridge: Any) -> None:
    fields = ["about"]
    found = await _result(bridge, "get_record", model=LEAD, record_id=1, fields=fields)
    assert found["record"]["about"] == f"{PARTNER},4"
    for model, name in ((LEAD, "about"), (EVENT, "res_id"), (ACTIVITY, "res_id")):
        for tool, query in (
            ("search_records", {"domain": [[f"{name}.name", "=", "x"]]}),
            ("search_records", {"domain": [[name, "any", [["name", "=", "x"]]]]}),
            ("search_records", {"order": f"{name}.name"}),
            ("aggregate_records", {"groupby": [f"{name}.name"]}),
        ):
            await _refusal(bridge, tool, model=model, **query)
    assert {call.method for call in odoo.calls} <= {"fields_get", "read"}


@pytest.mark.asyncio
async def test_a_reference_is_not_set_to_a_closed_model(odoo: Odoo, bridge: Any) -> None:
    for value in (
        f"{PARTNER},4",
        f" {PARTNER} ,4",
        f"{ATTACHMENT},{CLOSED_ROW}",
        "ir.cron,1",
        "x",
        f"{STAGE},x",
        [PARTNER, 4],
        {"model": PARTNER, "id": 4},
        4,
        True,
    ):
        values = {"about": value}
        await _refusal(bridge, "create_record", model=LEAD, values=values)
        await _refusal(bridge, "update_record", model=LEAD, record_id=1, values=values)
    assert odoo.changes == []
    for value in (f"{STAGE},5", f"{ATTACHMENT},{OPEN_ROW}", False, None, ""):
        await _result(bridge, "update_record", model=LEAD, record_id=1, values={"about": value})


# ---- fields that may hold a password or key ----------------------------------

#: As in every Odoo, on a model that is only open because something else is.
KEYS = {
    "l10n_edi_password": f("char"),
    "provider_api_key": f("char"),
    "x_studio_char_1": f("char", string="Kennwort"),
    "signing_key": f("binary"),
}
COMPANY = "res.company"


def _with_keys(odoo: Odoo) -> None:
    """The company has keys, and a lead shows one under a harmless name."""
    tables = odoo.tables
    tables.fields[COMPANY] |= KEYS
    tables.rows[COMPANY][1] |= dict.fromkeys(KEYS, SECRET)
    tables.fields[LEAD] |= {
        "company_id": f("many2one", COMPANY),
        "access_token": f("char", required=True),
        "company_note": taken("char", "company_id.provider_api_key"),
        "note_again": taken("char", "company_note"),
    }
    of_lead = ("access_token", "company_note", "note_again")
    tables.rows[LEAD][1] |= {"company_id": [1, "Mine"], **dict.fromkeys(of_lead, SECRET)}


_ONLY_CRM = dict.fromkeys(CHOSEN) | {"area_crm": "write"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "name"),
    [
        *((COMPANY, name) for name in KEYS),
        *((LEAD, name) for name in ("access_token", "company_note", "note_again")),
    ],
)
async def test_a_field_that_may_hold_a_key_is_never_read(odoo: Odoo, model: str, name: str) -> None:
    _with_keys(odoo)
    ways: list[tuple[str, dict[str, Any]]] = [
        ("get_record", {"record_id": 1, "fields": [name]}),
        ("get_record", {"record_id": 1, "fields": ["__all__", name]}),
        ("search_records", {"fields": ["name", name]}),
        ("search_records", {"domain": [[name, "=like", "p%"]]}),
        ("search_records", {"domain": ["|", ["name", "=", "x"], [name, "!=", False]]}),
        ("search_records", {"order": f"name, {name} desc"}),
        ("aggregate_records", {"domain": [[name, "=like", "p%"]]}),
        ("aggregate_records", {"groupby": [name]}),
        ("aggregate_records", {"aggregates": [f"{name}:max"]}),
        ("aggregate_records", {"groupby": ["name"], "order": f"{name}:max"}),
    ]
    uri = f"odoo://{model}/record/1/{name}"
    async with _bridge(odoo, **_ONLY_CRM) as bridge:
        texts = [await _refusal(bridge, tool, model=model, **query) for tool, query in ways]
        texts.append(await _refusal(bridge, "read_attachment", uri=uri))
        texts.append(await _unreadable(bridge, uri))
    for text in texts:
        assert f"'{name}' on '{model}' may hold a password or key" in text
        assert "never read" in text
        assert WHERE not in text  # no area opens it
    assert {call.method for call in odoo.calls} == {"fields_get"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "query"),
    [
        ("search_records", {"domain": [["company_id.provider_api_key", "=like", "p%"]]}),
        ("search_records", {"domain": [["company_id", "any", [["provider_api_key", "=", "p"]]]]}),
        ("search_records", {"order": "company_id.provider_api_key"}),
        ("aggregate_records", {"groupby": ["company_id.provider_api_key"]}),
        ("aggregate_records", {"aggregates": ["company_id.provider_api_key:max"]}),
    ],
)
async def test_nor_is_it_reached_through_a_link(
    odoo: Odoo, tool: str, query: dict[str, Any]
) -> None:
    _with_keys(odoo)
    async with _bridge(odoo, **_ONLY_CRM) as bridge:
        text = await _refusal(bridge, tool, model=LEAD, **query)
    assert f"'provider_api_key' on '{COMPANY}' may hold a password or key" in text
    assert {call.method for call in odoo.calls} == {"fields_get"}


@pytest.mark.asyncio
async def test_keys_are_not_offered(odoo: Odoo, bridge: Any) -> None:
    _with_keys(odoo)
    for model, closed in (
        (COMPANY, set(KEYS)),
        (LEAD, {"access_token", "company_note", "note_again"}),
    ):
        for fields in (None, [], ["__all__"]):
            found = await _result(bridge, "get_record", model=model, record_id=1, fields=fields)
            rows = await _result(bridge, "search_records", model=model, fields=fields)
            for row in (found["record"], *rows["records"]):
                assert not closed & row.keys()
            for note in (rows["note"], (found["metadata"] or {}).get("note")):
                assert "explicitly" not in (note or "")
        await _text(bridge, f"odoo://{model}/record/1")
        described = await _text(bridge, f"odoo://{model}/fields")
        assert not [name for name in closed if f"\n{name}:" in described]
        for names in (None, ["__all__"], ["name", *closed]):
            listed = await _result(bridge, "get_fields", model=model, field_names=names)
            assert not closed & {row["name"] for row in listed["fields"]}
            told = listed["note"].partition("may hold a password or key")[2].partition(".")[0]
            assert all(name in told for name in closed)
            assert "has no field" not in listed["note"]
    # Closed for what it shows, not for where it comes from.
    assert "company_note" not in listed["note"].partition("models that are not open")[2]


@pytest.mark.asyncio
async def test_a_file_that_holds_a_key_is_not_read_as_an_attachment(
    odoo: Odoo, bridge: Any
) -> None:
    _with_keys(odoo)
    odoo.tables.fields[LEAD]["signing_key"] = f("binary")
    odoo.tables.rows[ATTACHMENT][OPEN_ROW]["res_field"] = "signing_key"
    await _refusal(bridge, "read_attachment", attachment_id=OPEN_ROW)


@pytest.mark.asyncio
async def test_a_key_can_still_be_written(odoo: Odoo, bridge: Any) -> None:
    _with_rows(odoo, LEAD)
    _with_keys(odoo)
    values = {"access_token": "new"}
    for tool, more in _ways(LEAD, values):
        answer = await _result(bridge, tool, **more)
        assert "access_token" not in json.dumps(answer)
    assert odoo.changes


# ---- rows of the record itself ------------------------------------------------


@pytest.mark.asyncio
async def test_a_field_may_show_the_records_own_rows(odoo: Odoo, bridge: Any) -> None:
    """As a filter through the same list does."""
    odoo.tables.fields[LEAD]["activity_summary"] = taken("char", "activity_ids.summary")
    odoo.tables.fields[LEAD]["found_summary"] = taken("char", "found_ids.summary")
    odoo.tables.fields[LEAD]["found_ids"] = f("one2many", ACTIVITY)
    lead = {"model": LEAD, "record_id": 1}
    await _result(bridge, "get_record", **lead, fields=["activity_summary"])
    by_path = [["activity_ids.summary", "=", "x"], ["activity_summary", "=", "x"]]
    odoo.tables.rows[LEAD][1]["activity_ids.summary"] = "y"
    await _result(bridge, "search_records", model=LEAD, domain=by_path)
    await _refusal(bridge, "get_record", **lead, fields=["found_summary"])
    async with _bridge(odoo, area_activities=None) as without:
        text = await _refusal(without, "get_record", **lead, fields=["activity_summary"])
        assert f"'{ACTIVITY}'" in text


# ---- list_models -------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_models_shows_what_is_open_and_installed(bridge: Any) -> None:
    found = await _result(bridge, "list_models")
    listed = {row["model"]: row for row in found["models"]}
    # crm.tag, for one, is open but not installed here.
    opened = {LEAD, STAGE, ATTACHMENT, MESSAGE, ACTIVITY, VARIANT, LOG, EVENT, TEAM}
    assert listed.keys() == opened | {"res.users", "res.company", MODELS}
    assert listed[LEAD]["name"] == f"Name of {LEAD}"
    assert all(listed[LEAD]["operations"].values())
    assert listed["res.users"]["operations"]["write"] is False
    assert found["note"] is None
    templates = await _result(bridge, "list_resource_templates")
    assert templates["enabled_models"] == list(listed)[:10]
    assert templates["total_models"] == len(listed)


@pytest.mark.asyncio
async def test_describing_models_and_fields_reads_no_record(odoo: Odoo) -> None:
    """oc8 lets everybody have both answers (`metadata_tools`), so whatever
    they say comes from Odoo's description of itself and from the login."""
    async with _bridge(odoo, **{LEAD: "read"}) as bridge:
        await _result(bridge, "list_models")
        notes = [
            (await _result(bridge, "get_fields", model=model))["note"] or ""
            for model in (LEAD, EVENT, ATTACHMENT, MESSAGE, ACTIVITY, TEAM, VARIANT)
        ]
    # Fields of closed models, and links that can only be emptied, were told.
    assert any("partner_vat" in note for note in notes)
    assert any("Can be emptied" in note for note in notes)
    asked = {(call.model, call.method) for call in odoo.calls}
    records = {pair for pair in asked if pair[1] != "fields_get"}
    assert records == {(MODELS, "search"), (MODELS, "read")}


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "told"),
    [
        ({" crm.lead": "read"}, True),
        ({"Crm.Lead": "read"}, True),
        ({"area_accounting": "read"}, True),
        ({"crm.lead": "Read"}, True),
        ({"area_files": 1}, True),
        ({"crm.lead": "read"}, False),
        ({"ir.cron": "read", "res.users": "write"}, False),
    ],
)
async def test_list_models_says_when_an_entry_was_not_understood(
    odoo: Odoo, entries: dict[str, Any], told: bool
) -> None:
    """A model may be open further than the person meant it to be."""
    bridge = server.Bridge(_env(odoo.url, json.dumps({"area_crm": "delete", **entries})))
    found = await _result(bridge, "list_models")
    assert ("could not be read" in (found["note"] or "")) is told
    if told:
        assert WHERE in found["note"]
    assert found.keys() == {"models", "yolo_mode", "total", "total_available", "note", "error"}
    await bridge.aclose()
