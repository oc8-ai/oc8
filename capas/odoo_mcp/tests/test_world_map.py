"""What `[connections.world]` declares for Odoo, and that the bridge answers it
on both ways. `FakeOdoo` applies filters itself; that a real Odoo has these
fields and fills them as described can only be seen there."""

from __future__ import annotations

import json
import sys
import tomllib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from oc8.agent import mcp_pool
from oc8.capas.discovery import discover_plugins
from oc8.capas.i18n import translations_for
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.config import get_settings
from oc8.data_rights.areas import declared_call_areas
from oc8.world.contract import Condition, EntityDecl

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share (`test_bridge_server`)."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, TESTS)

from odoo_direct_server import DB, KEY, LOGIN, Call, DirectOdoo  # noqa: E402
from odoo_module_server import FakeOdoo, matches, ok, rpc  # noqa: E402

sys.path.remove(TESTS)
_evict()

PARTNER = "res.partner"
(FOUND,) = [
    found for found in discover_plugins([str(PLUGIN_ROOT.parent)]) if found.name == "odoo_mcp"
]


def _connection() -> ToolPackConnection:
    assert FOUND.valid and FOUND.manifest is not None, FOUND.error
    pack = parse_manifest(FOUND.manifest).tool_pack
    assert pack is not None
    return pack.connections[0]


CONNECTION = _connection()
assert CONNECTION.world is not None
WORLD = CONNECTION.world


# ---- the declaration ---------------------------------------------------------


def test_the_seven_models_are_declared() -> None:
    assert set(WORLD.entities) == {
        PARTNER,
        "crm.lead",
        "sale.order",
        "account.move",
        "helpdesk.ticket",
        "project.project",
        "project.task",
    }
    assert WORLD.place == ["url", "database"]


@pytest.mark.parametrize("model", WORLD.entities)
def test_every_declared_field_is_a_released_one(model: str) -> None:
    """By the file itself, not by the check that reads it."""
    raw = tomllib.loads((PLUGIN_ROOT / "tool_pack.toml").read_text())["connections"][0]
    released = set(raw["data_fields"][model]) - set(raw.get("field_areas", {}).get(model, {}))
    assert set(WORLD.entities[model].fields) <= released


@pytest.mark.parametrize("model", WORLD.entities)
def test_every_field_and_state_has_a_word_in_both_languages(model: str) -> None:
    entity = WORLD.entities[model]
    named = {*entity.facts, *([entity.status] if entity.status else [])}
    for query in WORLD.queries:
        named |= set(query.arguments[WORLD.page.fields]) if query.entity == model else set()
    assert entity.shown_as.keys() == named
    words = [one.label for one in entity.shown_as.values()]
    words += [word for one in entity.shown_as.values() for word in one.values.values()]
    assert not [word for word in words if not translations_for(FOUND.i18n, word).get("de")]
    # An amount without its currency says nothing.
    for name, one in entity.shown_as.items():
        assert (one.type == "money") == name.startswith("amount_"), name
        assert one.type != "money" or one.currency == "currency_id"


def test_every_state_an_event_or_a_filter_names_has_a_word() -> None:
    for model, entity in WORLD.entities.items():
        for name, one in entity.shown_as.items():
            tests = [test for test in entity.open_when or [] if test[0] == name]
            said = {to for event in entity.events if event.field == name for to in event.to}
            for _, _, to in tests:
                said |= {*to} if isinstance(to, list) else {to}
            # `false` is an empty field, which is not shown.
            assert said - {False} <= one.values.keys(), (model, name)


@pytest.mark.parametrize("model", WORLD.entities)
def test_no_text_no_cost_and_no_bank_data(model: str) -> None:
    kept = set(WORLD.entities[model].fields)
    assert not {f for f in kept if any(w in f for w in ("description", "note", "comment"))}
    assert not {f for f in kept if any(w in f for w in ("margin", "cost", "bank", "purchase"))}


def test_only_invoices_and_credit_notes_come_from_the_journal() -> None:
    move = WORLD.entities["account.move"]
    kinds = ["out_invoice", "out_refund", "in_invoice", "in_refund"]
    assert move.leave_out == [["move_type", "in", kinds]]
    assert {"amount_total", "amount_residual"} <= set(move.facts)


def test_a_private_to_do_stays_out() -> None:
    assert WORLD.entities["project.task"].leave_out == [["project_id", "!=", False]]


def test_a_task_can_be_read_without_the_state_odoo_16_lacks() -> None:
    task = WORLD.entities["project.task"]
    assert "state" in task.fields
    assert set(task.fields) - set(task.required_fields) == {"state"}


def test_an_address_or_a_colleague_brings_no_private_customer_in() -> None:
    partner = WORLD.entities[PARTNER]
    brings = {link.kind for link in partner.links if link.names_another}
    assert brings == {"belongs_to"}  # a daughter company
    order = WORLD.entities["sale.order"]
    assert [(link.entity, link.names_another) for link in order.links] == [(PARTNER, True)]


def test_a_name_is_searched_where_every_version_can_search() -> None:
    """Odoo 17 leaves a condition on `display_name` out, and finds everything."""
    for model, entity in WORLD.entities.items():
        searched = {test[0] for test in entity.named(["a", "b"], "ilike") if len(test) == 3}
        assert "display_name" not in searched, model
        assert searched == ({"name", "ref"} if model == "account.move" else {"name"})


def test_the_queries_are_those_of_a_customer() -> None:
    found = {query.key: (query.of, query.entity) for query in WORLD.queries}
    assert found == {
        "open_invoices": (PARTNER, "account.move"),
        "open_tickets": (PARTNER, "helpdesk.ticket"),
        "quotes_and_orders": (PARTNER, "sale.order"),
    }
    for query in WORLD.queries:
        assert "de" in translations_for(FOUND.i18n, query.label), query.label


def _query(key: str) -> dict[str, Any]:
    (query,) = [query for query in WORLD.queries if query.key == key]
    return query.call_arguments([1, 2])


def _finds(key: str, **row: Any) -> bool:
    return matches(_query(key)["domain"], {"partner_id": 2, **row}.__getitem__)


def test_quotes_and_orders_are_all_but_the_cancelled_ones() -> None:
    states = ("draft", "sent", "sale", "done", "cancel")
    found = [state for state in states if _finds("quotes_and_orders", state=state)]
    assert found == ["draft", "sent", "sale", "done"]
    assert _query("quotes_and_orders")["order"] == "date_order desc,id desc"
    assert not matches(
        _query("quotes_and_orders")["domain"], {"partner_id": 3, "state": "sale"}.__getitem__
    )


#: Every value a version from 16 to 20 has.
PAYMENT = ["not_paid", "in_payment", "paid", "partial", "reversed", "blocked", "invoicing_legacy"]


def test_an_unpaid_invoice_is_open_also_when_it_is_blocked() -> None:
    move = WORLD.entities["account.move"]
    due = ["not_paid", "partial", "blocked"]
    assert [
        p for p in PAYMENT if _holds(move.open_when, {"state": "posted", "payment_state": p})
    ] == due
    row = {"move_type": "out_invoice", "state": "posted"}
    assert [p for p in PAYMENT if _finds("open_invoices", **row, payment_state=p)] == due


def test_an_order_is_open_as_a_quote_only_and_confirmed_when_locked() -> None:
    order = WORLD.entities["sale.order"]
    states = ("draft", "sent", "sale", "done", "cancel")
    assert [s for s in states if _holds(order.open_when, {"state": s})] == ["draft", "sent"]
    (role,) = order.roles
    assert [s for s in states if _holds(role.when, {"state": s})] == ["sale", "done"]
    (confirmed,) = [event for event in order.events if event.what == "confirmed"]
    assert confirmed.to == ["sale", "done"]


def test_an_agent_is_still_refused_the_context() -> None:
    page = WORLD.page.arguments(PARTNER, fields=["name"], where=[], order="id", limit=1)
    assert WORLD.page.fixed == {"context": {"active_test": False}}
    assert declared_call_areas(CONNECTION, WORLD.list_tool, page) == frozenset({"contacts"})
    assert declared_call_areas(CONNECTION, WORLD.list_tool, page | WORLD.page.fixed) is None


def _partner(**more: Any) -> dict[str, Any]:
    plain = {"is_company": False, "type": "contact", "parent_id": False, "active": True}
    return {**plain, "partner_share": True, "employee": False, **more}


def _holds(condition: Condition | None, row: dict[str, Any]) -> bool:
    assert condition is not None
    return matches([list(test) for test in condition], row.__getitem__)


def _links(entity: EntityDecl, row: dict[str, Any]) -> list[tuple[str, str]]:
    return [(li.kind, li.field) for li in entity.links if li.when is None or _holds(li.when, row)]


@pytest.mark.parametrize("kind", ["invoice", "delivery", "other"])
def test_an_address_is_no_customer(kind: str) -> None:
    partner = WORLD.entities[PARTNER]
    part = partner.part_of
    assert part is not None
    assert (part.kind, part.field, part.entity) == ("address", "parent_id", PARTNER)
    assert _holds(part.when, _partner(type=kind, parent_id=1))
    # Neither a person of the company, nor the company, nor a customer without one.
    assert not _holds(part.when, _partner(parent_id=1))
    assert not _holds(part.when, _partner(is_company=True))
    assert not _holds(part.when, _partner(type=kind))


def test_a_person_works_at_the_company_and_a_daughter_does_not() -> None:
    partner = WORLD.entities[PARTNER]
    assert partner.kind == "person"
    assert partner.kind_when == {"is_company": {"true": "company"}}
    assert _links(partner, _partner(parent_id=1)) == [("works_at", "parent_id")]
    daughter = _partner(parent_id=1, is_company=True)
    assert _links(partner, daughter) == [("belongs_to", "parent_id")]


def test_a_private_customer_comes_only_with_a_record() -> None:
    alone = WORLD.entities[PARTNER].only_when_linked
    assert _holds(alone, _partner())
    assert not _holds(alone, _partner(parent_id=1))
    assert not _holds(alone, _partner(is_company=True))


# ---- through the bridge, as core calls it ------------------------------------

CUSTOMER, ARCHIVED, EMPLOYEE, PRIVATE, FORMER, WORKER = 1, 2, 3, 4, 5, 6
ROWS = {
    CUSTOMER: _partner(is_company=True, name="Solar21"),
    ARCHIVED: _partner(is_company=True, name="Old customer", active=False),
    EMPLOYEE: _partner(parent_id=9, name="Employee", partner_share=False),
    PRIVATE: _partner(parent_id=9, name="Home address", type="private"),
    # Odoo leaves an archived user out of `partner_share`, and an employee may
    # never have had one.
    FORMER: _partner(parent_id=9, name="Former employee", employee=True),
    WORKER: _partner(name="Worker without a user", employee=True),
}


class Partners:
    """Contacts as Odoo gives them: without `active_test` in the context a
    search leaves the archived ones out."""

    def __init__(self) -> None:
        self.calls: list[Call] = []

    def run(self, call: Call) -> Any:
        assert call.model == PARTNER
        self.calls.append(call)
        return getattr(self, f"_{call.method}")(call)

    def _found(self, call: Call) -> list[int]:
        every = call.kwargs.get("context", {}).get("active_test") is False
        return [
            i
            for i, row in ROWS.items()
            if (every or row["active"]) and matches(call.args[0], row.__getitem__)
        ]

    def _fields_get(self, call: Call) -> Any:
        kinds = {"is_company": "boolean", "active": "boolean", "partner_share": "boolean"}
        kinds["employee"] = "boolean"
        kinds |= {"type": "selection", "name": "char", "write_date": "datetime"}
        fields = {n: {"type": k, "string": n, "store": True} for n, k in kinds.items()}
        fields |= {n: {"type": "char", "string": n, "store": True} for n in ("vat", "email")}
        fields["parent_id"] = {"type": "many2one", "relation": PARTNER, "store": True}
        return fields | {"id": {"type": "integer", "store": True}}

    def _search(self, call: Call) -> Any:
        return self._found(call)

    def _search_count(self, call: Call) -> Any:
        return len(self._found(call))

    def _read(self, call: Call) -> Any:
        ids, names = call.args
        return [{"id": i, **{n: ROWS[i][n] for n in names if n != "id"}} for i in ids]


def _direct(version: int) -> Callable[[Partners], FakeOdoo]:
    def made(partners: Partners) -> FakeOdoo:
        fake = DirectOdoo(version)
        fake.run = partners.run
        return fake

    return made


def _module(partners: Partners) -> FakeOdoo:
    fake = FakeOdoo()
    fake.execute = lambda request: rpc(partners.run(Call(*request.rpc[3:])))
    fake.routes["/mcp/models"] = fake._rest(
        lambda r: ok({"models": [{"model": PARTNER, "name": "Contact"}]})
    )
    return fake


WAYS = {
    "direct_json2": ("direct", _direct(19)),
    "direct_jsonrpc": ("direct", _direct(17)),
    "module": ("module", _module),
}
Fetch = Callable[..., Awaitable[dict[str, Any]]]


@pytest_asyncio.fixture(params=WAYS)
async def fetch(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Fetch, Partners]]:
    """A page of contacts through oc8's pool and the bridge's own process."""
    access, make = WAYS[request.param]
    partners = Partners()
    fake = make(partners)
    await fake.start()
    env = {"PYTHONPATH": str(PLUGIN_ROOT), "ODOO_URL": fake.url, "ODOO_DB": DB}
    env |= {"ODOO_USER": LOGIN, "ODOO_PASSWORD": KEY, "ODOO_API_KEY": KEY, "ODOO_ACCESS": access}
    env |= {"ODOO_MODELS": json.dumps({"area_contacts": "read"})}
    monkeypatch.setattr(get_settings(), "outbound_allowed_private", "127.0.0.1/32")

    async def call(where: list[Any], fixed: dict[str, Any]) -> dict[str, Any]:
        page = WORLD.page.arguments(
            PARTNER, fields=["id", "name"], where=where, order="write_date,id", limit=100
        )
        text = await mcp_pool.call(
            uuid.uuid4(),
            command=sys.executable,
            args=["-m", "mcp_bridge"],
            env=env,
            tool=WORLD.list_tool,
            arguments=page | fixed,
            identity=mcp_pool.NOBODY,
            system="Odoo",
            read=True,
        )
        answer = json.loads(text)
        assert not any(answer[name] for name in WORLD.page.incomplete), answer
        return {
            "ids": [row["id"] for row in answer[WORLD.page.records]],
            "total": answer[WORLD.page.total],
        }

    yield call, partners
    await mcp_pool.close_all()
    await fake.stop()


@pytest.mark.asyncio
async def test_the_system_finds_by_name_and_by_key(
    fetch: tuple[Fetch, Partners], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the map asks it with a person's own login."""
    call, _ = fetch
    rows = {
        1: _partner(name="Solar Werke Bonn", vat="DE811234565", email="Info@solar.de"),
        2: _partner(name="Werke Bonn", vat=False, email="a@b.de"),
        3: _partner(name="Bonner SOLAR-Werke", vat="DE1", email=False),
    }
    monkeypatch.setitem(globals(), "ROWS", rows)
    contains = WORLD.page.contains
    named = WORLD.entities[PARTNER].named(["werke", "solar"], contains)
    for where, found in (
        (named, [1, 3]),
        ([["vat", contains, "de811234565"]], [1]),
        ([["email", contains, "info@solar.de"]], [1]),
        ([["vat", "!=", False]], [1, 3]),
    ):
        assert await call(where, WORLD.page.fixed) == {"ids": found, "total": len(found)}


@pytest.mark.asyncio
async def test_employees_stay_out(fetch: tuple[Fetch, Partners]) -> None:
    call, partners = fetch
    everybody = await call([], WORLD.page.fixed)
    assert everybody == {"ids": list(ROWS), "total": len(ROWS)}
    kept = await call(WORLD.entities[PARTNER].leave_out, WORLD.page.fixed)
    assert kept == {"ids": [CUSTOMER, ARCHIVED], "total": 2}
    # Core adds it last: a condition before it, operators included, stays apart.
    either = ["|", ["name", "=", "Solar21"], ["name", "=", "Former employee"]]
    behind = await call([*either, *WORLD.entities[PARTNER].leave_out], WORLD.page.fixed)
    assert behind == {"ids": [CUSTOMER], "total": 1}
    kept = await call(WORLD.entities[PARTNER].leave_out, WORLD.page.fixed)
    # The bridge hands the filter on as it is and asks for no value of its field.
    asked = [c for c in partners.calls if c.method in ("search", "search_count")][-2:]
    assert [c.args[0] for c in asked] == [WORLD.entities[PARTNER].leave_out] * 2
    read = {name for c in partners.calls if c.method == "read" for name in c.args[1]}
    assert read == {"id", "name"}


@pytest.mark.asyncio
async def test_archived_records_come_only_with_what_core_adds(
    fetch: tuple[Fetch, Partners],
) -> None:
    call, _ = fetch
    leave_out = WORLD.entities[PARTNER].leave_out
    assert await call(leave_out, {}) == {"ids": [CUSTOMER], "total": 1}
    assert await call(leave_out, WORLD.page.fixed) == {"ids": [CUSTOMER, ARCHIVED], "total": 2}
