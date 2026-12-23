"""Rows that belong to records of other models: files, messages, activities.

An open `ir.attachment` or `mail.message` must not show what belongs to a
closed model, whichever tool or resource asks and whichever way it goes. Runs
against `odoo_module_server`, which evaluates the domains it is sent.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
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

from mcp_bridge import owners, reads, server  # noqa: E402
from mcp_bridge.owned import ATTACHMENT, MESSAGE, OWNED  # noqa: E402
from odoo_module_server import (  # noqa: E402
    DB,
    KEY,
    LOGIN,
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

PARTNER, READ_ONLY, CLOSED, IR_MODEL = "res.partner", "x.readonly", "x.off", "ir.model"
#: Enabled, but not for reading.
NO_READ = "x.noread"
ALL = frozenset({"read", "write", "create", "unlink"})
SECRET = "TOPSECRET"
#: Rows of each table: whose they are, by id.
OPEN_ROW, CLOSED_ROW, FREE_ROW, READ_ONLY_ROW, NO_READ_ROW = 1, 2, 3, 4, 5
OWNER_OF = {
    OPEN_ROW: PARTNER,
    CLOSED_ROW: CLOSED,
    FREE_ROW: False,
    READ_ONLY_ROW: READ_ONLY,
    NO_READ_ROW: NO_READ,
}
#: Not in the table, but built like one of them.
CUSTOM = "x.custom.log"
MODEL_IDS = {41: PARTNER, 42: CLOSED}


def f(kind: str, relation: str | None = None, **more: Any) -> dict[str, Any]:
    entry = {"type": kind, "string": kind, "required": False, "readonly": False, "store": True}
    return entry | ({"relation": relation} if relation else {}) | more


COMMON = {
    "id": f("integer", readonly=True),
    "display_name": f("char", readonly=True, store=False),
    "name": f("char"),
}


def _table(model: str) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """Fields and rows of one of the models that hold rows of others."""
    owned = OWNED[model]
    fields = dict(COMMON)
    rows: dict[int, dict[str, Any]] = {
        i: {"id": i, "display_name": f"row {i}", "name": f"row {i}"} for i in OWNER_OF
    }
    for i in (CLOSED_ROW, NO_READ_ROW):
        rows[i]["display_name"] = rows[i]["name"] = SECRET
    for name, id_name in owned.owners:
        fields |= {name: f("char"), id_name: f("many2one_reference")}
        for i, owner in OWNER_OF.items():
            rows[i] |= {name: owner, id_name: 1 if owner else False}
    if owned.link:
        fields[owned.link] = f("many2one", owned.behind)
        for i in OWNER_OF:
            rows[i][owned.link] = [i, "row"]
    for link in owned.named_by:
        fields[link] = f("many2one", IR_MODEL)
        for i in OWNER_OF:
            rows[i][link] = False
    return fields, rows


class Odoo(FakeOdoo):
    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, dict[str, Any]] = {
            PARTNER: {
                **COMMON,
                "attachment_ids": f("many2many", ATTACHMENT),
                "main_file_id": f("many2one", ATTACHMENT),
                "message_ids": f("one2many", MESSAGE, relation_field="res_id"),
                "user_message_ids": f(
                    "one2many", MESSAGE, relation_field="res_id", related="user_id.message_ids"
                ),
                "found_ids": f("one2many", MESSAGE),
                "rating_ids": f("one2many", "rating.rating", relation_field="res_id"),
            },
            READ_ONLY: dict(COMMON),
            CLOSED: dict(COMMON),
            NO_READ: dict(COMMON),
            CUSTOM: {**COMMON, "model": f("char"), "res_id": f("integer")},
            IR_MODEL: {**COMMON, "model": f("char")},
        }
        self.rows: dict[str, dict[int, dict[str, Any]]] = {
            PARTNER: {
                1: {
                    "id": 1,
                    "display_name": "Partner",
                    "name": "Partner",
                    "attachment_ids": [OPEN_ROW, CLOSED_ROW],
                    "main_file_id": False,
                    "message_ids": [OPEN_ROW],
                }
            },
            READ_ONLY: {1: {"id": 1, "display_name": "R", "name": "R"}},
            CUSTOM: {
                i: {"id": i, "name": f"row {i}", "model": owner, "res_id": 1}
                for i, owner in OWNER_OF.items()
            },
            IR_MODEL: {i: {"id": i, "model": name} for i, name in MODEL_IDS.items()},
        }
        for model in OWNED:
            self.fields[model], self.rows[model] = _table(model)
        self.fields[ATTACHMENT] |= {
            "res_field": f("char"),
            "datas": f("binary"),
            "raw": f("binary"),
            "index_content": f("text"),
            "mimetype": f("char"),
            "type": f("char"),
            "url": f("char"),
            "file_size": f("integer"),
            "create_date": f("datetime"),
        }
        for i, row in self.rows[ATTACHMENT].items():
            content = SECRET if i == CLOSED_ROW else "open"
            row |= {
                "res_field": False,
                "datas": "VE9QU0VDUkVU",
                "raw": "VE9QU0VDUkVU",
                "index_content": content,
                "mimetype": "text/plain",
                "type": "binary",
                "url": False,
                "file_size": 9,
                "create_date": "2026-01-15 12:00:00",
            }
        self.fields[MESSAGE] |= {
            "body": f("html"),
            "parent_id": f("many2one", MESSAGE),
            "child_ids": f("one2many", MESSAGE, relation_field="parent_id"),
            "attachment_ids": f("many2many", ATTACHMENT),
            "notification_ids": f(
                "one2many", "mail.notification", relation_field="mail_message_id"
            ),
        }
        for i, row in self.rows[MESSAGE].items():
            row |= {
                "body": SECRET if i == CLOSED_ROW else "hello",
                "parent_id": False,
                "child_ids": [],
                "attachment_ids": [],
                "notification_ids": [i],
            }
        self.allowed = dict.fromkeys(self.fields, ALL) | {
            READ_ONLY: frozenset({"read"}),
            CLOSED: frozenset(),
            NO_READ: frozenset({"write", "create"}),
        }
        self.execute = self._execute
        self.access = self._access
        self.routes["/mcp/models"] = self._rest(
            lambda r: ok({"models": [{"model": m, "name": m} for m in self.enabled()]})
        )

    def enabled(self) -> list[str]:
        return [model for model, allowed in self.allowed.items() if allowed]

    def _access(self, request: Request) -> Reply:
        model = request.path.split("/")[3]
        if model not in self.allowed:
            return refused(404, f"Model '{model}' not found in Odoo instance.")
        allowed = self.allowed[model]
        operations = {o: o in allowed for o in ALL}
        return ok({"model": model, "enabled": bool(allowed), "operations": operations})

    def _execute(self, request: Request) -> Reply:
        *_, model, method, args, kwargs = request.rpc
        return rpc(getattr(self, f"do_{method}")(model, *args, **kwargs))

    def _found(self, model: str, domain: list[Any]) -> list[int]:
        if model == ATTACHMENT and not any(c[0] in ("id", "res_field") for c in domain):
            domain = [["res_field", "=", False], *domain]  # what Odoo does by itself
        rows = self.rows[model].items()
        value = self._value
        return [i for i, row in rows if matches(domain, lambda path, r=row: value(model, r, path))]

    def _value(self, model: str, row: dict[str, Any], path: str) -> Any:
        name, _, rest = path.partition(".")
        if not rest:
            return row[name]
        relation = self.fields[model][name]["relation"]
        if not row[name]:
            return False
        return self._value(relation, self.rows[relation][row[name][0]], rest)

    def do_fields_get(self, model: str, attributes: list[str], allfields: Any = None) -> Any:
        return {
            name: {k: v for k, v in entry.items() if k in attributes}
            for name, entry in self.fields[model].items()
            if not allfields or name in allfields
        }

    def do_search(self, model: str, domain: list[Any], **more: Any) -> Any:
        return self._found(model, domain)[: more.get("limit")]

    def do_search_count(self, model: str, domain: list[Any], context: Any = None) -> int:
        return len(self._found(model, domain))

    def do_formatted_read_group(
        self, model: str, domain: list[Any], groupby: list[str], limit: int, **more: Any
    ) -> Any:
        found = [self.rows[model][i] for i in self._found(model, domain)]

        def key_of(row: dict[str, Any]) -> tuple[Any, ...]:
            values = [self._value(model, row, name.partition(":")[0]) for name in groupby]
            return tuple(tuple(v) if isinstance(v, list) else v for v in values)

        keys = [key_of(row) for row in found]
        if not groupby:
            keys = keys or [()]
        return [
            {**dict(zip(groupby, key, strict=True)), "__count": len(found) and keys.count(key)}
            for key in dict.fromkeys(keys)
        ][:limit]

    def do_read(self, model: str, ids: list[int], names: list[str], context: Any = None) -> Any:
        rows = self.rows[model]
        return [{"id": i, **{n: rows[i].get(n, False) for n in names}} for i in ids if i in rows]

    def do_create(self, model: str, values: Any) -> Any:
        return [90 + i for i in range(len(values))] if isinstance(values, list) else 90

    def do_write(self, model: str, ids: list[int], values: Any) -> bool:
        return True

    def do_unlink(self, model: str, ids: list[int]) -> bool:
        return True

    def do_message_post(self, model: str, record_id: int, **message: Any) -> int:
        return 77

    def sent(self, *methods: str) -> list[tuple[Any, ...]]:
        calls = [r.rpc for r in self.requests if r.path == "/mcp/xmlrpc/object"]
        return [(c[3], c[4], c[5]) for c in calls if c[4] in methods]

    @property
    def changes(self) -> list[tuple[Any, ...]]:
        return self.sent("create", "write", "unlink", "message_post")


@pytest_asyncio.fixture
async def odoo() -> AsyncIterator[Odoo]:
    fake = Odoo()
    await fake.start()
    yield fake
    await fake.stop()


@pytest_asyncio.fixture
async def bridge(odoo: Odoo) -> AsyncIterator[Any]:
    made = server.Bridge(
        {"ODOO_URL": odoo.url, "ODOO_DB": DB, "ODOO_USER": LOGIN, "ODOO_API_KEY": KEY}
    )
    yield made
    await made.aclose()


async def _result(bridge: Any, name: str, /, **arguments: Any) -> dict[str, Any]:
    answer = await bridge.call_tool(name, arguments)
    assert answer.is_error is False, answer.content[0].text
    return answer.structured_content


async def _refusal(bridge: Any, name: str, /, **arguments: Any) -> str:
    answer = await bridge.call_tool(name, arguments)
    assert answer.is_error is True, answer.structured_content
    assert SECRET not in answer.content[0].text
    return answer.content[0].text


async def _unreadable(bridge: Any, uri: str) -> str:
    with pytest.raises(MCPError) as caught:
        await bridge.read_resource(uri)
    return caught.value.error.message


EVERY = pytest.mark.parametrize("model", OWNED)
VISIBLE = [OPEN_ROW, FREE_ROW, READ_ONLY_ROW]


# ---- reading -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_where_an_event_points_is_left_to_the_module(odoo: Odoo, bridge: Any) -> None:
    event = "calendar.event"
    odoo.fields[event] = {
        **COMMON,
        "res_model": f("char"),
        "res_id": f("many2one_reference"),
        "about": f("reference"),
    }
    odoo.rows[event] = {1: {"id": 1, "name": "x"}}
    odoo.allowed[event] = ALL
    values = {"res_model": CLOSED, "res_id": 1, "about": f"{CLOSED},1"}
    await _result(bridge, "create_record", model=event, values=values)
    await _result(bridge, "update_record", model=event, record_id=1, values=values)
    assert len(odoo.changes) == 2


@pytest.mark.asyncio
async def test_related_fields_are_left_to_the_module(odoo: Odoo, bridge: Any) -> None:
    """Only the direct way closes them (see test_bridge_policy)."""
    odoo.fields[PARTNER] |= {
        "off_id": f("many2one", CLOSED),
        "off_name": f("char", related="off_id.name", store=False),
    }
    odoo.rows[PARTNER][1]["off_name"] = "shown"
    found = await _result(bridge, "get_record", model=PARTNER, record_id=1, fields=["off_name"])
    assert found["record"]["off_name"] == "shown"
    listed = await _result(bridge, "get_fields", model=PARTNER)
    assert "off_name" in {row["name"] for row in listed["fields"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["datas", "raw"])
async def test_a_field_of_an_attachment_needs_the_same_access_as_the_file(
    bridge: Any, odoo: Odoo, name: str
) -> None:
    def uri(row: int) -> str:
        return f"odoo://ir.attachment/record/{row}/{name}"

    text = "attachment 2 belongs to 'x.off', which is not accessible via MCP"
    assert text in await _refusal(bridge, "read_attachment", uri=uri(CLOSED_ROW))
    assert text in await _unreadable(bridge, uri(CLOSED_ROW))
    odoo.rows[ATTACHMENT][OPEN_ROW]["res_field"] = "hidden"
    text = "belongs to a field of 'res.partner' that this user cannot see"
    assert text in await _refusal(bridge, "read_attachment", uri=uri(OPEN_ROW))
    assert text in await _unreadable(bridge, uri(OPEN_ROW))
    assert not any(name in args[1] for _, _, args in odoo.sent("read"))
    assert (await _result(bridge, "read_attachment", uri=uri(FREE_ROW)))["text"] == SECRET


@pytest.mark.asyncio
@EVERY
async def test_only_rows_of_open_models_are_found_and_counted(
    bridge: Any, odoo: Odoo, model: str
) -> None:
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == (VISIBLE, 3)
    either = ["|", ["name", "=", SECRET], ["name", "=", "row 1"]]
    found = await _result(bridge, "search_records", model=model, domain=either, fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == ([OPEN_ROW], 1)
    groups = (await _result(bridge, "aggregate_records", model=model))["groups"]
    assert groups[0]["__count"] == 3
    listed = (await bridge.read_resource(f"odoo://{model}/search")).text
    assert SECRET not in listed
    assert "Total records: 3" in listed
    assert "Total count: 3" in (await bridge.read_resource(f"odoo://{model}/count")).text


@pytest.mark.asyncio
@EVERY
async def test_a_row_of_a_closed_model_cannot_be_read(bridge: Any, odoo: Odoo, model: str) -> None:
    text = "belongs to 'x.off', which is not accessible via MCP"
    arguments = {"model": model, "fields": ["name"]}
    assert text in await _refusal(bridge, "get_record", record_id=CLOSED_ROW, **arguments)
    assert text in await _unreadable(bridge, f"odoo://{model}/record/{CLOSED_ROW}")
    assert not any("name" in args[1] for _, _, args in odoo.sent("read"))
    for row in VISIBLE:
        found = await _result(bridge, "get_record", record_id=row, **arguments)
        assert found["record"] == {"id": row, "name": f"row {row}"}
    assert "Record not found" in await _refusal(bridge, "get_record", record_id=99, **arguments)


@pytest.mark.asyncio
async def test_a_rating_needs_both_of_its_owners(bridge: Any, odoo: Odoo) -> None:
    odoo.rows["rating.rating"][OPEN_ROW]["parent_res_model"] = CLOSED
    found = await _result(bridge, "search_records", model="rating.rating", fields=["name"])
    assert [r["id"] for r in found["records"]] == [FREE_ROW, READ_ONLY_ROW]
    assert "'x.off'" in await _refusal(
        bridge, "get_record", model="rating.rating", record_id=OPEN_ROW
    )


@pytest.mark.asyncio
async def test_a_file_of_a_message_follows_the_message(bridge: Any, odoo: Odoo) -> None:
    file = odoo.rows[ATTACHMENT][OPEN_ROW]
    file |= {"res_model": MESSAGE, "res_id": CLOSED_ROW}
    assert "mail.message record 2 belongs to 'x.off'" in await _refusal(
        bridge, "read_attachment", attachment_id=OPEN_ROW
    )
    assert "'x.off'" in await _refusal(
        bridge, "list_record_attachments", model=MESSAGE, record_id=CLOSED_ROW
    )
    found = await _result(bridge, "search_records", model=ATTACHMENT, fields=["name"])
    assert OPEN_ROW not in [r["id"] for r in found["records"]]
    file["res_id"] = OPEN_ROW
    assert (await _result(bridge, "read_attachment", attachment_id=OPEN_ROW))["kind"] == "text"
    listed = await _result(bridge, "list_record_attachments", model=MESSAGE, record_id=OPEN_ROW)
    assert [a["id"] for a in listed["attachments"]] == [OPEN_ROW]


@pytest.mark.asyncio
async def test_without_messages_only_rows_without_one_are_seen(bridge: Any, odoo: Odoo) -> None:
    odoo.allowed[MESSAGE] = frozenset()
    odoo.rows["sms.sms"][FREE_ROW]["mail_message_id"] = False
    found = await _result(bridge, "search_records", model="sms.sms", fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == ([FREE_ROW], 1)
    await _result(bridge, "get_record", model="sms.sms", record_id=FREE_ROW, fields=["name"])
    assert "mail.message" in await _refusal(
        bridge, "get_record", model="sms.sms", record_id=OPEN_ROW
    )


@pytest.mark.asyncio
async def test_a_table_that_hides_the_owner_is_refused(bridge: Any, odoo: Odoo) -> None:
    del odoo.fields[MESSAGE]["model"]
    for name in ("search_records", "aggregate_records"):
        assert "cannot be told" in await _refusal(bridge, name, model=MESSAGE)
    assert "cannot be told" in await _refusal(bridge, "get_record", model=MESSAGE, record_id=1)
    assert odoo.sent("search", "search_count", "read", "formatted_read_group") == []


@pytest.mark.asyncio
async def test_the_names_of_linked_rows_are_filtered_too(bridge: Any, odoo: Odoo) -> None:
    found = await _result(
        bridge, "get_record", model=PARTNER, record_id=1, fields=["attachment_ids"]
    )
    assert found["record"]["attachment_ids"] == [OPEN_ROW, CLOSED_ROW]
    assert found["related_summaries"] == {
        "attachment_ids": [{"id": OPEN_ROW, "display_name": "row 1"}]
    }


@pytest.mark.asyncio
async def test_only_owners_that_occur_are_looked_up(bridge: Any, odoo: Odoo) -> None:
    for _ in range(3):
        await _result(bridge, "search_records", model=MESSAGE, fields=["name"])
    asked = [r.path.split("/")[3] for r in odoo.requests if r.path.endswith("/access")]
    assert sorted(asked) == sorted([MESSAGE, PARTNER, READ_ONLY, CLOSED, NO_READ])
    assert odoo.count("/mcp/models") == 0
    own = [["name", "=", "row 1"]]
    odoo.requests.clear()
    await _result(bridge, "search_records", model=MESSAGE, domain=own, fields=["name"])
    (grouped,), (searched,) = odoo.sent("formatted_read_group"), odoo.sent("search")
    assert grouped[2] == [own]
    assert searched[2] == [[*own, "|", ["model", "=", False], ["model", "in", [PARTNER]]]]


@pytest.mark.asyncio
async def test_owners_that_cannot_all_be_listed_are_refused(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owners, "MAX_OWNERS", 4)
    for name in ("search_records", "aggregate_records"):
        assert "Narrow the domain" in await _refusal(bridge, name, model=MESSAGE)
    monkeypatch.setattr(owners, "MAX_OWNERS", 5)
    await _result(bridge, "search_records", model=MESSAGE, fields=["name"])
    odoo.do_formatted_read_group = lambda *a, **k: [{"__count": 1}]  # type: ignore[method-assign]
    assert "expected form" in await _refusal(bridge, "search_records", model=MESSAGE)
    assert len(odoo.sent("search")) == 1


def _cannot_group_through_a_link(odoo: Odoo) -> None:
    """As before Odoo 19."""

    def execute(request: Request) -> Reply:
        *_, model, method, args, kwargs = request.rpc
        if method == "formatted_read_group":
            return fault(1, f"The method '{model}.formatted_read_group' does not exist")
        if method == "read_group":
            assert "." not in kwargs["groupby"][0]
            groups = odoo.do_formatted_read_group(
                model, *args, groupby=kwargs["groupby"], limit=kwargs["limit"]
            )
            return rpc(groups)
        return odoo._execute(request)

    odoo.execute = execute


@pytest.mark.asyncio
async def test_an_odoo_that_cannot_group_through_a_link(bridge: Any, odoo: Odoo) -> None:
    """Then the owners of all messages are looked up."""
    _cannot_group_through_a_link(odoo)
    for _ in range(2):
        found = await _result(bridge, "search_records", model="mail.notification", fields=["name"])
        assert ([r["id"] for r in found["records"]], found["total"]) == (VISIBLE, 3)
    assert {model for model, _, _ in odoo.sent("read_group")} == {MESSAGE}


@pytest.mark.asyncio
async def test_such_an_odoo_groups_a_documents_own_owners_as_well(bridge: Any, odoo: Odoo) -> None:
    _cannot_group_through_a_link(odoo)
    for row in odoo.rows[ATTACHMENT].values():
        row |= {"res_model": False, "res_id": False}
    found = await _result(bridge, "search_records", model="documents.document", fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == (VISIBLE, 3)


@pytest.mark.asyncio
async def test_a_grouping_that_fails_is_told(bridge: Any, odoo: Odoo) -> None:
    odoo.execute = lambda request: (
        fault(2, "No grouping today") if "read_group" in request.rpc[4] else odoo._execute(request)
    )
    assert "No grouping today" in await _refusal(bridge, "search_records", model="mail.followers")
    assert {m for m, _, _ in odoo.sent("formatted_read_group", "read_group")} == {"mail.followers"}
    assert odoo.sent("search") == []


@pytest.mark.asyncio
async def test_a_file_of_a_row_that_follows_a_message_is_not_found(bridge: Any, odoo: Odoo) -> None:
    """A notification has no field that looks like an owner's name."""
    odoo.rows[ATTACHMENT][OPEN_ROW] |= {"res_model": "mail.notification", "res_id": CLOSED_ROW}
    found = await _result(bridge, "search_records", model=ATTACHMENT, fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == ([FREE_ROW, READ_ONLY_ROW], 2)


@pytest.mark.asyncio
async def test_a_model_built_like_one_of_them_is_treated_as_one(bridge: Any, odoo: Odoo) -> None:
    found = await _result(bridge, "search_records", model=CUSTOM, fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == (VISIBLE, 3)
    assert "'x.off'" in await _refusal(bridge, "get_record", model=CUSTOM, record_id=CLOSED_ROW)
    assert "'x.off'" in await _refusal(bridge, "delete_record", model=CUSTOM, record_id=CLOSED_ROW)
    assert "'x.off'" in await _refusal(
        bridge, "create_record", model=CUSTOM, values={"model": CLOSED}
    )
    odoo.fields[PARTNER]["log_ids"] = f("many2many", CUSTOM)
    domain = [["log_ids.name", "ilike", "TOP"]]
    bridge.backend()  # its definitions were not read yet
    text = await _refusal(bridge, "search_records", model=PARTNER, domain=domain)
    assert "can belong to other models" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["calendar.event", "ir.actions.act_window", "ir.model.data"])
async def test_a_model_that_only_points_elsewhere_is_left_alone(
    bridge: Any, odoo: Odoo, model: str
) -> None:
    odoo.fields[model], odoo.rows[model] = odoo.fields[CUSTOM], odoo.rows[CUSTOM]
    odoo.allowed[model] = ALL
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert found["total"] == len(OWNER_OF)
    await _result(bridge, "get_record", model=model, record_id=CLOSED_ROW, fields=["name"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"model": f("many2one", IR_MODEL)}, {"res_id": f("char")}])
async def test_other_fields_of_these_names_mean_nothing(
    bridge: Any, odoo: Odoo, change: dict[str, Any]
) -> None:
    odoo.fields[CUSTOM] |= change
    found = await _result(bridge, "search_records", model=CUSTOM, fields=["name"])
    assert found["total"] == len(OWNER_OF)


@pytest.mark.asyncio
@pytest.mark.parametrize("document", ["documents.document", "quotation.document"])
async def test_a_document_of_its_own_is_seen(bridge: Any, odoo: Odoo, document: str) -> None:
    _file_of(odoo, document, OPEN_ROW)
    odoo.rows[document][OPEN_ROW] |= {"res_model": document, "res_id": OPEN_ROW}
    found = await _result(bridge, "search_records", model=document, fields=["name"])
    assert [r["id"] for r in found["records"]] == VISIBLE
    await _result(bridge, "get_record", model=document, record_id=OPEN_ROW, fields=["name"])


@pytest.mark.asyncio
async def test_files_stored_for_a_field_are_in_no_generic_read(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[ATTACHMENT][OPEN_ROW]["res_field"] = "hidden"
    odoo.rows[ATTACHMENT][READ_ONLY_ROW]["res_field"] = "name"
    rows = [OPEN_ROW, FREE_ROW, READ_ONLY_ROW]
    for domain in ([], [["id", "in", rows]], ["|", ["res_field", "=", False], ["id", "!=", 0]]):
        arguments = {"model": ATTACHMENT, "domain": domain}
        found = await _result(bridge, "search_records", fields=["index_content"], **arguments)
        assert ([r["id"] for r in found["records"]], found["total"]) == ([FREE_ROW], 1)
        groups = (await _result(bridge, "aggregate_records", **arguments))["groups"]
        assert groups[0]["__count"] == 1
    named = await _result(
        bridge, "get_record", model=PARTNER, record_id=1, fields=["attachment_ids"]
    )
    assert named["related_summaries"] is None
    assert "Total count: 1" in (await bridge.read_resource("odoo://ir.attachment/count")).text
    arguments = {"model": ATTACHMENT, "fields": ["index_content"]}
    text = "belongs to a field of 'res.partner' that this user cannot see"
    assert text in await _refusal(bridge, "get_record", record_id=OPEN_ROW, **arguments)
    await _result(bridge, "get_record", record_id=READ_ONLY_ROW, **arguments)


@pytest.mark.asyncio
async def test_other_models_are_searched_as_before(bridge: Any, odoo: Odoo) -> None:
    await _result(bridge, "search_records", model=PARTNER, fields=["name"])
    assert {repr(args) for _, _, args in odoo.sent("search", "search_count")} == {"[[]]"}
    assert odoo.sent("formatted_read_group") == []


# ---- through other models ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain",
    [
        [["attachment_ids.index_content", "ilike", "TOP"]],
        [["attachment_ids", "any", [["index_content", "ilike", "TOP"]]]],
        [["attachment_ids", "ilike", "TOP"]],
        [["main_file_id.index_content", "ilike", "TOP"]],
        [["user_message_ids.body", "ilike", "TOP"]],
        [["found_ids.body", "ilike", "TOP"]],
        [["rating_ids.name", "ilike", "TOP"]],
        [["message_ids.parent_id.body", "ilike", "TOP"]],
        [["message_ids.child_ids.body", "ilike", "TOP"]],
        [["message_ids.attachment_ids.index_content", "ilike", "TOP"]],
    ],
    ids=repr,
)
async def test_a_condition_cannot_look_into_rows_of_others(
    bridge: Any, odoo: Odoo, domain: list[Any]
) -> None:
    for name in ("search_records", "aggregate_records"):
        text = await _refusal(bridge, name, model=PARTNER, domain=domain)
        assert "can belong to other models" in text
    assert odoo.sent("search", "search_count", "formatted_read_group") == []


@pytest.mark.asyncio
async def test_groups_cannot_name_rows_of_others(bridge: Any, odoo: Odoo) -> None:
    for spec in ("attachment_ids", "attachment_ids.index_content"):
        text = await _refusal(bridge, "aggregate_records", model=PARTNER, groupby=[spec])
        assert "can belong to other models" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain",
    [
        [["message_ids.body", "ilike", "x"]],
        [["message_ids", "any", [["body", "ilike", "x"]]]],
        [["message_ids.notification_ids.name", "ilike", "x"]],
        [["attachment_ids", "=", False]],
        [["attachment_ids", "in", [1]]],
    ],
    ids=repr,
)
async def test_the_records_own_messages_and_plain_ids_can_be_asked_for(
    bridge: Any, odoo: Odoo, domain: list[Any]
) -> None:
    odoo._found = lambda model, domain: [1]  # type: ignore[method-assign]
    await _result(bridge, "search_records", model=PARTNER, domain=domain, fields=["name"])
    assert odoo.sent("search")[0][2] == [domain]


# ---- writing -----------------------------------------------------------------


@pytest.mark.asyncio
@EVERY
@pytest.mark.parametrize("row", [CLOSED_ROW, READ_ONLY_ROW])
async def test_a_row_is_changed_only_with_the_right_to_change_its_owner(
    bridge: Any, odoo: Odoo, model: str, row: int
) -> None:
    values = {"name": "x"}
    each = [{"id": OPEN_ROW, "values": values}, {"id": row, "values": values}]
    ways: list[tuple[str, dict[str, Any]]] = [
        ("update_record", {"record_id": row, "values": values}),
        ("update_records", {"record_ids": [OPEN_ROW, row], "values": values}),
        ("update_records", {"updates": each}),
        ("delete_record", {"record_id": row}),
        ("post_message", {"record_id": row, "body": "x"}),
        ("upload_attachment", {"record_id": row, "name": "a", "data": "eA=="}),
    ]
    owner = OWNER_OF[row]
    why = "is not accessible" if owner == CLOSED else "may not be changed"
    for name, arguments in ways:
        text = await _refusal(bridge, name, model=model, **arguments)
        assert f"belongs to '{owner}'" in text
        assert why in text
    assert odoo.changes == []
    for allowed in (OPEN_ROW, FREE_ROW):
        await _result(bridge, "update_record", model=model, record_id=allowed, values=values)
        await _result(bridge, "delete_record", model=model, record_id=allowed)
    assert len(odoo.changes) == 4


@pytest.mark.asyncio
async def test_the_content_of_a_closed_models_file_cannot_be_replaced(
    bridge: Any, odoo: Odoo
) -> None:
    for name in ("raw", "datas", "name"):
        text = await _refusal(
            bridge, "update_record", model=ATTACHMENT, record_id=CLOSED_ROW, values={name: "eA=="}
        )
        assert "attachment 2 belongs to 'x.off'" in text
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"attachment_ids": [[1, CLOSED_ROW, {"name": "x"}]]},
        {"attachment_ids": [[2, CLOSED_ROW, 0]]},
        {"message_ids": [[1, CLOSED_ROW, {"body": "x"}]]},
        {"message_ids": [[2, CLOSED_ROW]]},
        {"message_ids": [[3, CLOSED_ROW]]},
        {"message_ids": [[4, CLOSED_ROW]]},
        {"message_ids": [[6, 0, [CLOSED_ROW]]]},
        {"message_ids": [CLOSED_ROW]},
        {"message_ids": [[1, OPEN_ROW, {"notification_ids": [[2, CLOSED_ROW]]}]]},
    ],
    ids=repr,
)
async def test_nested_commands_need_the_same_right(
    bridge: Any, odoo: Odoo, values: dict[str, Any]
) -> None:
    ways: list[tuple[str, dict[str, Any]]] = [
        ("create_record", {"values": values}),
        ("create_records", {"records": [{"name": "x"}, values]}),
        ("update_record", {"record_id": 1, "values": values}),
        ("update_records", {"record_ids": [1], "values": values}),
        ("update_records", {"updates": [{"id": 1, "values": values}]}),
    ]
    for name, arguments in ways:
        assert "belongs to 'x.off'" in await _refusal(bridge, name, model=PARTNER, **arguments)
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [[[5]], [[6, 0, []]], False], ids=repr)
async def test_a_list_that_can_hold_rows_of_others_is_not_emptied(
    bridge: Any, odoo: Odoo, value: Any
) -> None:
    text = await _refusal(
        bridge, "update_record", model=MESSAGE, record_id=OPEN_ROW, values={"child_ids": value}
    )
    assert "one by one" in text
    assert odoo.changes == []
    given = {"model": PARTNER, "record_id": 1, "values": {"message_ids": value}}
    if value is False:
        assert "Pass [[5]] to empty it" in await _refusal(bridge, "update_record", **given)
        assert odoo.changes == []
    else:
        await _result(bridge, "update_record", **given)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [m for m, owned in OWNED.items() if owned.owners])
@pytest.mark.parametrize("owner", [CLOSED, READ_ONLY])
async def test_a_row_cannot_be_given_to_such_an_owner(
    bridge: Any, odoo: Odoo, model: str, owner: str
) -> None:
    for name, id_name in OWNED[model].owners:
        values = {name: owner, id_name: 1}
        assert f"'{owner}'" in await _refusal(bridge, "create_record", model=model, values=values)
        assert f"'{owner}'" in await _refusal(
            bridge, "update_record", model=model, record_id=FREE_ROW, values=values
        )
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "values"),
    [
        ({"res_model": MESSAGE, "res_id": OPEN_ROW}, {"res_id": CLOSED_ROW}),
        ({"res_model": PARTNER, "res_id": CLOSED_ROW}, {"res_model": MESSAGE}),
        ({"res_model": PARTNER, "res_id": 1}, {"res_field": "hidden"}),
    ],
    ids=["only the id", "only the model", "only the field"],
)
async def test_half_an_owner_is_checked_with_the_half_that_is_there(
    bridge: Any, odoo: Odoo, now: dict[str, Any], values: dict[str, Any]
) -> None:
    odoo.rows[ATTACHMENT][OPEN_ROW] |= now
    each = [{"id": FREE_ROW, "values": {"name": "x"}}, {"id": OPEN_ROW, "values": values}]
    ways: list[tuple[str, dict[str, Any]]] = [
        ("update_record", {"model": ATTACHMENT, "record_id": OPEN_ROW, "values": values}),
        ("update_records", {"model": ATTACHMENT, "record_ids": [3, OPEN_ROW], "values": values}),
        ("update_records", {"model": ATTACHMENT, "updates": each}),
        (
            "update_record",
            {
                "model": PARTNER,
                "record_id": 1,
                "values": {"attachment_ids": [[1, OPEN_ROW, values]]},
            },
        ),
    ]
    for name, arguments in ways:
        text = await _refusal(bridge, name, **arguments)
        assert "belongs to" in text
        assert "'x.off'" in text or "cannot see" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_half_an_owner_named_by_the_id_of_its_model(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[IR_MODEL][43] = {"id": 43, "model": MESSAGE}
    odoo.rows["mail.activity"][OPEN_ROW]["res_id"] = CLOSED_ROW
    arguments = {"model": "mail.activity", "record_id": OPEN_ROW, "values": {"res_model_id": 43}}
    text = await _refusal(bridge, "update_record", **arguments)
    assert "mail.message record 2 belongs to 'x.off'" in text
    odoo.rows["mail.activity"][OPEN_ROW]["res_id"] = OPEN_ROW
    await _result(bridge, "update_record", **arguments)


@pytest.mark.asyncio
async def test_an_owner_named_by_the_id_of_its_model_is_looked_up(bridge: Any, odoo: Odoo) -> None:
    async def create(model_id: int) -> Any:
        values = {"res_model_id": model_id, "res_id": 1}
        return await bridge.call_tool("create_record", {"model": "mail.activity", "values": values})

    assert (await create(41)).is_error is False
    assert "'x.off'" in (await create(42)).content[0].text
    odoo.allowed[IR_MODEL] = frozenset()
    odoo.requests.clear()
    bridge.backend()._access.clear()
    odoo.rows["mail.activity"][OPEN_ROW]["res_model_id"] = 41
    text = (await create(41)).content[0].text
    assert "cannot be told which model 41 is" in text
    assert "ir.model" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_mail_cannot_be_made_of_a_closed_models_message(bridge: Any, odoo: Odoo) -> None:
    for model in ("mail.mail", "mail.notification"):
        values = {"mail_message_id": CLOSED_ROW}
        text = await _refusal(bridge, "create_record", model=model, values=values)
        assert "mail.message record 2 belongs to 'x.off'" in text
    assert odoo.changes == []


# ---- what the check sees is what Odoo acts on --------------------------------


def _file_of(odoo: Odoo, model: Any, record_id: Any) -> None:
    """Make the open file one of this record."""
    odoo.rows[ATTACHMENT][OPEN_ROW] |= {"res_model": model, "res_id": record_id}


async def _all_refuse_the_file(bridge: Any, odoo: Odoo, text: str) -> None:
    found = await _result(bridge, "search_records", model=ATTACHMENT, fields=["name"])
    assert OPEN_ROW not in [r["id"] for r in found["records"]]
    arguments = {"model": ATTACHMENT, "record_id": OPEN_ROW}
    for tool, more in (
        ("get_record", {}),
        ("update_record", {"values": {"name": "x"}}),
        ("delete_record", {}),
    ):
        assert text in await _refusal(bridge, tool, **arguments, **more)
    assert text in await _refusal(bridge, "read_attachment", attachment_id=OPEN_ROW)
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_chain_goes_on_through_a_model_that_is_not_in_the_table(
    bridge: Any, odoo: Odoo
) -> None:
    _file_of(odoo, CUSTOM, CLOSED_ROW)
    await _all_refuse_the_file(bridge, odoo, "x.custom.log record 2 belongs to 'x.off'")
    for name in ("create_record", "update_record"):
        values = {"name": "x", "res_model": CUSTOM, "res_id": CLOSED_ROW}
        more = {"record_id": FREE_ROW} if name == "update_record" else {}
        text = await _refusal(bridge, name, model=ATTACHMENT, values=values, **more)
        assert "belongs to 'x.off'" in text
    _file_of(odoo, CUSTOM, OPEN_ROW)
    await _result(bridge, "get_record", model=ATTACHMENT, record_id=OPEN_ROW)


@pytest.mark.asyncio
async def test_a_chain_without_an_end_is_refused(bridge: Any, odoo: Odoo) -> None:
    _file_of(odoo, MESSAGE, OPEN_ROW)
    odoo.rows[MESSAGE][OPEN_ROW] |= {"model": ATTACHMENT, "res_id": OPEN_ROW}
    await _all_refuse_the_file(bridge, odoo, "in a circle")
    _file_of(odoo, ATTACHMENT, OPEN_ROW)
    await _all_refuse_the_file(bridge, odoo, "in a circle")


@pytest.mark.asyncio
async def test_a_very_long_chain_is_refused(bridge: Any, odoo: Odoo) -> None:
    file = dict(odoo.rows[ATTACHMENT][FREE_ROW])
    for i in range(100, 130):
        odoo.rows[ATTACHMENT][i] = file | {"id": i, "res_model": ATTACHMENT, "res_id": i + 1}
    odoo.rows[ATTACHMENT][130] = file | {"id": 130}
    arguments = {"model": ATTACHMENT, "fields": ["name"]}
    await _result(bridge, "get_record", record_id=125, **arguments)
    assert "too many" in await _refusal(bridge, "get_record", record_id=100, **arguments)


@pytest.mark.asyncio
async def test_a_chain_that_ends_in_a_missing_row_is_refused(bridge: Any, odoo: Odoo) -> None:
    _file_of(odoo, MESSAGE, 999)
    await _all_refuse_the_file(bridge, odoo, "cannot be told")


@pytest.mark.asyncio
async def test_a_document_and_its_file_may_name_each_other(bridge: Any, odoo: Odoo) -> None:
    document = "documents.document"
    odoo.rows[document][OPEN_ROW] |= {"res_model": False, "res_id": False}
    _file_of(odoo, document, OPEN_ROW)
    found = await _result(bridge, "search_records", model=document, fields=["name"])
    assert OPEN_ROW in [r["id"] for r in found["records"]]
    for model in (document, ATTACHMENT):
        await _result(bridge, "get_record", model=model, record_id=OPEN_ROW, fields=["name"])


@pytest.mark.asyncio
async def test_a_document_follows_its_file_too(bridge: Any, odoo: Odoo) -> None:
    document = "documents.document"
    odoo.rows[document][OPEN_ROW]["attachment_id"] = [CLOSED_ROW, "file"]
    found = await _result(bridge, "search_records", model=document, fields=["name"])
    assert OPEN_ROW not in [r["id"] for r in found["records"]]
    text = await _refusal(bridge, "get_record", model=document, record_id=OPEN_ROW)
    assert "attachment 2 belongs to 'x.off'" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["2", 2.0, True, 2.5, [2], [2, "x"], 0, -2, "", 2**31], ids=repr)
async def test_an_owner_id_is_empty_or_a_plain_id(bridge: Any, odoo: Odoo, value: Any) -> None:
    values = {"name": "x", "res_model": MESSAGE, "res_id": value}
    for tool, more in (("create_record", {}), ("update_record", {"record_id": FREE_ROW})):
        text = await _refusal(bridge, tool, model=ATTACHMENT, values=values, **more)
        assert "res_id: it takes a record id or false" in text
    text = await _refusal(
        bridge,
        "update_record",
        model=PARTNER,
        record_id=1,
        values={"attachment_ids": [[1, FREE_ROW, {"res_id": value}]]},
    )
    assert "res_id: it takes a record id or false" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_an_owner_id_kept_as_text_is_not_understood(bridge: Any, odoo: Odoo) -> None:
    letter = "snailmail.letter"
    odoo.fields[letter]["res_id"] = f("char")
    values = {"model": MESSAGE, "res_id": "1"}
    text = await _refusal(bridge, "create_record", model=letter, values=values)
    assert "res_id: it takes a record id or false" in text
    odoo.rows[letter][OPEN_ROW]["res_id"] = "1"
    text = await _refusal(bridge, "get_record", model=letter, record_id=OPEN_ROW)
    assert "cannot be told" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["res_model", "res_field"])
@pytest.mark.parametrize("value", [0, True, 5, ["res.partner"], {}], ids=repr)
async def test_an_owner_name_is_a_text(bridge: Any, odoo: Odoo, field: str, value: Any) -> None:
    values = {"name": "x", field: value}
    text = await _refusal(bridge, "create_record", model=ATTACHMENT, values=values)
    assert f"values.{field}: it takes" in text


@pytest.mark.asyncio
async def test_name_and_link_of_an_owner_have_to_agree(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[IR_MODEL][43] = {"id": 43, "model": MESSAGE}
    for name, link in ((PARTNER, 43), (MESSAGE, 41), (False, 41), (PARTNER, False)):
        values = {"res_model": name, "res_model_id": link, "res_id": 1}
        for tool, more in (("create_record", {}), ("update_record", {"record_id": FREE_ROW})):
            text = await _refusal(bridge, tool, model="mail.activity", values=values, **more)
            assert "name different models" in text
    assert odoo.changes == []
    values = {"res_model": PARTNER, "res_model_id": 41, "res_id": 1}
    await _result(bridge, "create_record", model="mail.activity", values=values)


@pytest.mark.asyncio
async def test_an_owner_derived_from_another_link(bridge: Any, odoo: Odoo) -> None:
    """The name follows `rule_id`; which model that means is not known here."""
    odoo.fields[CUSTOM] |= {
        "rule_id": f("many2one", PARTNER),
        "model": f("char", related="rule_id.name", readonly=True),
    }
    for tool, more in (("create_record", {}), ("update_record", {"record_id": FREE_ROW})):
        text = await _refusal(bridge, tool, model=CUSTOM, values={"rule_id": 1}, **more)
        assert "rule_id decides which model" in text
    odoo.fields[CUSTOM] |= {
        "rule_id": f("many2one", IR_MODEL),
        "model": f("char", related="rule_id.model", readonly=True),
    }
    bridge.backend()
    fresh = server.Bridge(bridge._env)
    try:
        text = await _refusal(fresh, "create_record", model=CUSTOM, values={"rule_id": 42})
        assert "'x.off'" in text
        await _result(fresh, "create_record", model=CUSTOM, values={"rule_id": 41})
    finally:
        await fresh.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("participant", ["marketing.participant", "x.participant"])
async def test_an_owner_derived_over_two_links(bridge: Any, odoo: Odoo, participant: str) -> None:
    """The campaign sets the model of its participants."""
    odoo.fields[participant] = {**odoo.fields["marketing.participant"]}
    odoo.rows[participant] = odoo.rows["marketing.participant"]
    odoo.allowed[participant] = ALL
    odoo.fields[participant] |= {
        "campaign_id": f("many2one", PARTNER),
        "model_id": f("many2one", IR_MODEL, related="campaign_id.model_id", readonly=True),
        "model_name": f("char", related="model_id.model", readonly=True),
    }
    for tool, more in (("create_record", {}), ("update_record", {"record_id": FREE_ROW})):
        values = {"campaign_id": 1, "res_id": 1}
        text = await _refusal(bridge, tool, model=participant, values=values, **more)
        assert "campaign_id decides which model" in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_list_over_the_owner_id_sets_that_id_itself(bridge: Any, odoo: Odoo) -> None:
    """Odoo puts the record's id into `res_id`, whatever the row names as its
    model: partner 1 would become message 1."""
    odoo.fields[PARTNER]["file_ids"] = f("one2many", ATTACHMENT, relation_field="res_id")
    odoo.rows[ATTACHMENT][FREE_ROW] |= {"res_model": MESSAGE, "res_id": OPEN_ROW}
    commands = [
        [0, 0, {"name": "x", "res_model": MESSAGE}],
        [0, 0, {"name": "x", "res_model": READ_ONLY}],
        [0, 0, {"name": "x", "res_id": 1}],
        [4, FREE_ROW],
        [6, 0, [FREE_ROW]],
    ]
    for command in commands:
        for tool, more in (("create_record", {}), ("update_record", {"record_id": 1})):
            await _refusal(bridge, tool, model=PARTNER, values={"file_ids": [command]}, **more)
    assert odoo.changes == []
    for command in ([0, 0, {"name": "x", "res_model": PARTNER}], [0, 0, {"name": "x"}], [4, 1]):
        values = {"file_ids": [command]}
        await _result(bridge, "update_record", model=PARTNER, record_id=1, values=values)


DOCUMENT = "documents.document"


async def _refused_by_id(bridge: Any, odoo: Odoo, model: str, text: str) -> None:
    for tool, more in (
        ("get_record", {"fields": ["name"]}),
        ("update_record", {"values": {"name": "x"}}),
        ("delete_record", {}),
    ):
        refusal = await _refusal(bridge, tool, model=model, record_id=OPEN_ROW, **more)
        assert text in refusal
    assert odoo.changes == []


def _documents_name_themselves(odoo: Odoo) -> None:
    for i in OWNER_OF:
        odoo.rows[DOCUMENT][i] |= {"res_model": DOCUMENT, "res_id": i}
        odoo.rows[ATTACHMENT][i] |= {"res_model": DOCUMENT, "res_id": i}


@pytest.mark.asyncio
async def test_documents_that_name_themselves_cost_two_reads_a_page(
    bridge: Any, odoo: Odoo
) -> None:
    _documents_name_themselves(odoo)
    arguments = {"model": DOCUMENT, "fields": ["name"], "limit": 2}
    found = await _result(bridge, "search_records", **arguments)
    assert ([r["id"] for r in found["records"]], found["total"]) == ([1, 2], len(OWNER_OF))
    assert len(odoo.sent("search")) == 1
    assert '"id"' not in json.dumps(odoo.sent("search", "search_count"))
    owners_read = [(m, a[0]) for m, _, a in odoo.sent("read") if "res_model" in a[1]]
    assert owners_read == [(DOCUMENT, [1, 2]), (ATTACHMENT, [1, 2])]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [DOCUMENT, "quotation.document"])
@pytest.mark.parametrize("through_the_file", [False, True])
async def test_a_document_that_names_another_one_follows_that_one(
    bridge: Any, odoo: Odoo, model: str, through_the_file: bool
) -> None:
    if through_the_file:
        odoo.rows[model][OPEN_ROW] |= {"res_model": False, "res_id": False}
        _file_of(odoo, model, CLOSED_ROW)
    else:
        odoo.rows[model][OPEN_ROW] |= {"res_model": model, "res_id": CLOSED_ROW}
    await _refused_by_id(bridge, odoo, model, "belongs to 'x.off'")
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert [r["id"] for r in found["records"]] == [FREE_ROW, READ_ONLY_ROW]
    assert found["total"] == 3  # a rare row that only the look at the page finds
    assert found["note"] == owners.LEFT_OUT  # the same as when nothing was dropped
    assert "fewer records than its limit" in owners.LEFT_OUT


@pytest.fixture
def filed(odoo: Odoo) -> Odoo:
    """Documents that name themselves, and one that belongs to a closed one."""
    _documents_name_themselves(odoo)
    odoo.rows[DOCUMENT][OPEN_ROW]["name"] = SECRET
    odoo.rows[DOCUMENT][OPEN_ROW]["res_id"] = CLOSED_ROW
    odoo.rows[DOCUMENT][CLOSED_ROW] |= {"res_model": CLOSED, "res_id": 1}
    odoo.fields[DOCUMENT] |= {
        "date": f("date"),
        "write_date": f("datetime"),
        "flag": f("boolean"),
        "kind": f("selection"),
        "partner_id": f("many2one", PARTNER),
        "folder_id": f("many2one", DOCUMENT),
        "size": f("integer"),
        "note": f("text"),
        "tag_ids": f("many2many", PARTNER),
        "extra": f("properties"),
    }
    for row in odoo.rows[DOCUMENT].values():
        row |= {"date": "2026-01-01", "write_date": "2026-01-01 00:00:00", "flag": True}
        row |= {"kind": "binary", "partner_id": [1, "Partner"], "folder_id": [1, SECRET]}
    return odoo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        {"groupby": ["name"]},
        {"groupby": ["kind", "name"]},
        {"groupby": ["note"]},
        {"groupby": ["size"]},
        {"groupby": ["id"]},
        {"groupby": ["res_id"]},
        {"groupby": ["tag_ids"]},
        {"groupby": ["extra"]},
        {"aggregates": ["name:array_agg"]},
        {"aggregates": ["__count", "name:min"]},
        {"aggregates": ["name:max"]},
        {"aggregates": ["date:max"]},
        {"aggregates": ["size:min"]},
        {"aggregates": ["id:recordset"]},
        {"aggregates": ["name"]},
        {"aggregates": ["name:SUM_of_new_kind"]},
        {"groupby": ["kind"], "order": "name:min"},
        {"groupby": ["kind"], "order": "kind, name desc"},
    ],
    ids=repr,
)
async def test_groups_that_could_show_a_closed_document_are_refused(
    bridge: Any, filed: Odoo, query: dict[str, Any]
) -> None:
    text = await _refusal(bridge, "aggregate_records", model=DOCUMENT, **query)
    assert "Use search_records" in text
    # Only the one for the owners was sent.
    assert len(filed.sent("formatted_read_group")) == 1


@pytest.mark.asyncio
async def test_groups_by_a_property_or_over_a_link(
    bridge: Any, filed: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def checked(*args: Any, **more: Any) -> list[str]:
        return []

    monkeypatch.setattr(reads, "check_query", checked)
    monkeypatch.setattr(reads, "closed_groupings", checked)
    for spec in ("partner_id.name", "extra.color"):
        text = await _refusal(bridge, "aggregate_records", model=DOCUMENT, groupby=[spec])
        assert "Use search_records" in text


@pytest.mark.asyncio
async def test_groups_that_show_no_content_stay_possible(bridge: Any, filed: Odoo) -> None:
    for query in (
        {},
        {"groupby": ["kind"], "order": "kind desc, __count"},
        {"groupby": ["flag", "partner_id"]},
        {"groupby": ["date:month", "write_date:day"]},
        {
            "groupby": ["kind"],
            "aggregates": ["__count", "name:count", "name:count_distinct", "size:sum", "size:avg"],
            "order": "size:sum desc",
        },
    ):
        found = await _result(bridge, "aggregate_records", model=DOCUMENT, **query)
        assert found["groups"][0]["__count"] == 4
    found = await _result(bridge, "aggregate_records", model=DOCUMENT, groupby=["folder_id"])
    assert found["groups"] == [{"folder_id": 1, "__count": 4}]  # the folder may be closed
    assert SECRET not in json.dumps(found)
    assert "folder_id were withheld" in found["note"]


@pytest.mark.asyncio
async def test_other_groups_are_not_limited(bridge: Any, odoo: Odoo) -> None:
    for model in (MESSAGE, PARTNER):
        found = await _result(bridge, "aggregate_records", model=model, groupby=["name"])
        assert found["groups"]


@pytest.mark.asyncio
async def test_a_closed_document_on_a_full_page_costs_few_requests(bridge: Any, odoo: Odoo) -> None:
    row, file = odoo.rows[DOCUMENT][FREE_ROW], odoo.rows[ATTACHMENT][FREE_ROW]
    page = range(101, 201)
    for i in page:
        own = {"res_model": DOCUMENT, "res_id": i}
        odoo.rows[ATTACHMENT][i] = file | own | {"id": i}
        odoo.rows[DOCUMENT][i] = row | own | {"id": i, "attachment_id": [i, "file"]}
    odoo.rows[DOCUMENT][137]["res_id"] = CLOSED_ROW
    arguments = {"domain": [["id", "in", list(page)]], "fields": ["name"], "limit": 100}
    found = await _result(bridge, "search_records", model=DOCUMENT, **arguments)
    assert [r["id"] for r in found["records"]] == [i for i in page if i != 137]
    assert len(odoo.sent("read")) <= 40


@pytest.mark.asyncio
async def test_a_longer_circle_through_the_file_is_refused(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[DOCUMENT][OPEN_ROW] |= {"res_model": False, "res_id": False}
    _file_of(odoo, MESSAGE, OPEN_ROW)
    odoo.rows[MESSAGE][OPEN_ROW] |= {"model": DOCUMENT, "res_id": OPEN_ROW}
    await _refused_by_id(bridge, odoo, DOCUMENT, "in a circle")


@pytest.mark.asyncio
async def test_a_list_of_wrappers_of_a_file_can_hold_rows_of_others(
    bridge: Any, odoo: Odoo
) -> None:
    odoo.fields[ATTACHMENT]["wrapper_ids"] = f("one2many", DOCUMENT, relation_field="attachment_id")
    domain = [["wrapper_ids.name", "ilike", "TOP"]]
    text = await _refusal(bridge, "search_records", model=ATTACHMENT, domain=domain)
    assert "can belong to other models" in text


# ---- models that are not in the table ----------------------------------------

WRAPPER = "x.wrapper"


def _add(odoo: Odoo, model: str, fields: dict[str, Any], values: Any) -> None:
    """A custom model; `values` makes the owner fields of a row."""
    odoo.fields[model], odoo.allowed[model] = {**COMMON, **fields}, ALL
    odoo.rows[model] = {
        i: {"id": i, "name": SECRET if i in (CLOSED_ROW, NO_READ_ROW) else f"row {i}"}
        | values(i, owner)
        for i, owner in OWNER_OF.items()
    }


async def _only_open_rows(bridge: Any, odoo: Odoo, model: str) -> None:
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert ([r["id"] for r in found["records"]], found["total"]) == (VISIBLE, 3)
    arguments = {"model": model, "record_id": CLOSED_ROW}
    for tool, more in (
        ("get_record", {}),
        ("update_record", {"values": {"name": "x"}}),
        ("delete_record", {}),
    ):
        assert "'x.off'" in await _refusal(bridge, tool, **arguments, **more)
    for row in VISIBLE:
        await _result(bridge, "get_record", model=model, record_id=row, fields=["name"])
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["res_model_name", "model_name", "model_model"])
async def test_other_names_of_the_owner_field_count(bridge: Any, odoo: Odoo, name: str) -> None:
    fields = {name: f("char"), "res_id": f("integer")}
    _add(odoo, WRAPPER, fields, lambda i, owner: {name: owner, "res_id": 1})
    await _only_open_rows(bridge, odoo, WRAPPER)


@pytest.mark.asyncio
async def test_the_label_of_a_model_is_not_taken_for_its_name(bridge: Any, odoo: Odoo) -> None:
    fields = {"model_name": f("char"), "model_model": f("char"), "res_id": f("integer")}
    _add(
        odoo,
        WRAPPER,
        fields,
        lambda i, owner: {"model_name": "Contact", "model_model": owner, "res_id": 1},
    )
    await _only_open_rows(bridge, odoo, WRAPPER)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_id", [False, True])
async def test_a_wrapper_of_a_file_follows_the_file(bridge: Any, odoo: Odoo, with_id: bool) -> None:
    fields = {
        "file_id": f("many2one", ATTACHMENT),
        "res_model": f("char", related="file_id.res_model", store=False),
    }
    if with_id:
        fields["res_id"] = f("many2one_reference", related="file_id.res_id", store=False)
    _add(
        odoo,
        WRAPPER,
        fields,
        lambda i, owner: {"file_id": [i, "file"], "res_model": owner, "res_id": 1},
    )
    await _only_open_rows(bridge, odoo, WRAPPER)
    text = await _refusal(
        bridge, "create_record", model=WRAPPER, values={"file_id": CLOSED_ROW, "name": "x"}
    )
    assert "'x.off'" in text
    odoo.rows[ATTACHMENT][OPEN_ROW]["res_field"] = "hidden"
    text = await _refusal(bridge, "get_record", model=WRAPPER, record_id=OPEN_ROW)
    assert "a field of 'res.partner' that this user cannot see" in text
    _file_of(odoo, WRAPPER, OPEN_ROW)
    odoo.rows[ATTACHMENT][OPEN_ROW]["res_field"] = False
    odoo.rows[WRAPPER][OPEN_ROW]["res_model"] = WRAPPER
    found = await _result(bridge, "search_records", model=WRAPPER, fields=["name"])
    assert OPEN_ROW in [r["id"] for r in found["records"]]
    _file_of(odoo, WRAPPER, CLOSED_ROW)
    found = await _result(bridge, "search_records", model=WRAPPER, fields=["name"])
    assert OPEN_ROW not in [r["id"] for r in found["records"]]


@pytest.mark.asyncio
async def test_a_wrapper_of_something_that_follows_a_link_is_not_searched(
    bridge: Any, odoo: Odoo
) -> None:
    """Whose a notification is, only its message says: a domain on the wrapper
    cannot look that far."""
    fields = {
        "notification_id": f("many2one", "mail.notification"),
        "model": f("char", related="notification_id.mail_message_id.model", store=False),
    }
    _add(
        odoo,
        WRAPPER,
        fields,
        lambda i, owner: {"notification_id": owner and [i, "n"], "model": owner},
    )
    found = await _result(bridge, "search_records", model=WRAPPER, fields=["name"])
    assert [r["id"] for r in found["records"]] == [FREE_ROW]
    await _result(bridge, "get_record", model=WRAPPER, record_id=OPEN_ROW, fields=["name"])
    assert "'x.off'" in await _refusal(bridge, "get_record", model=WRAPPER, record_id=CLOSED_ROW)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_file_field", [False, True])
async def test_a_wrapper_of_a_document_follows_the_documents_file(
    bridge: Any, odoo: Odoo, has_file_field: bool
) -> None:
    """The document itself names an open owner; only its file is closed."""
    fields = {
        "document_id": f("many2one", DOCUMENT),
        "res_model": f("char", related="document_id.res_model", store=False),
        "res_id": f("many2one_reference", related="document_id.res_id", store=False),
    }
    if has_file_field:
        fields["res_field"] = f("char", related="document_id.attachment_id.res_field")
    _add(
        odoo,
        WRAPPER,
        fields,
        lambda i, owner: {"document_id": [i, "d"], "res_model": PARTNER, "res_id": 1},
    )
    for row in odoo.rows[WRAPPER].values():
        row["res_field"] = False
    for row in odoo.rows[DOCUMENT].values():
        row |= {"res_model": PARTNER, "res_id": 1}
    text = await _refusal(bridge, "get_record", model=WRAPPER, record_id=CLOSED_ROW)
    assert "attachment 2 belongs to 'x.off'" in text
    await _result(bridge, "get_record", model=WRAPPER, record_id=OPEN_ROW, fields=["name"])
    found = await _result(bridge, "search_records", model=WRAPPER, fields=["name"])
    assert CLOSED_ROW not in [r["id"] for r in found["records"]]
    values = {"document_id": CLOSED_ROW}
    text = await _refusal(bridge, "create_record", model=WRAPPER, values=values)
    assert "attachment 2 belongs to 'x.off'" in text


@pytest.mark.asyncio
async def test_half_a_pair_taken_from_a_file_does_not_replace_the_look_at_it(
    bridge: Any, odoo: Odoo
) -> None:
    """The id is the row's own, so the pair is not the one of the file."""
    fields = {
        "file_id": f("many2one", ATTACHMENT),
        "res_model": f("char", related="file_id.res_model"),
        "res_field": f("char", related="file_id.res_field"),
        "res_id": f("integer"),
    }
    _add(
        odoo,
        WRAPPER,
        fields,
        lambda i, owner: (
            {"file_id": [i, "f"], "res_model": MESSAGE, "res_id": OPEN_ROW} | {"res_field": False}
        ),
    )
    odoo.rows[ATTACHMENT][OPEN_ROW] |= {"res_model": MESSAGE, "res_id": CLOSED_ROW}
    text = await _refusal(bridge, "get_record", model=WRAPPER, record_id=OPEN_ROW)
    assert "'x.off'" in text


BETWEEN = "x.between"


async def _is_closed(bridge: Any, odoo: Odoo, model: str) -> None:
    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_records", {}),
        ("aggregate_records", {}),
        ("get_record", {"record_id": OPEN_ROW}),
        ("update_record", {"record_id": OPEN_ROW, "values": {"name": "x"}}),
        ("delete_record", {"record_id": OPEN_ROW}),
        ("create_record", {"values": {"name": "x"}}),
    ]
    if odoo.allowed[ATTACHMENT]:
        calls.append(("list_record_attachments", {"record_id": OPEN_ROW}))
    for tool, arguments in calls:
        assert "cannot be told" in await _refusal(bridge, tool, model=model, **arguments)
    odoo.fields[PARTNER]["wrapper_ids"] = f("many2many", model)
    odoo.rows[PARTNER][1]["wrapper_ids"] = [OPEN_ROW]
    fresh = server.Bridge(bridge._env)
    try:
        domain = [["wrapper_ids.name", "ilike", "TOP"]]
        text = await _refusal(fresh, "search_records", model=PARTNER, domain=domain)
        assert "can belong to other models" in text
        arguments = {"model": PARTNER, "record_id": 1, "fields": ["wrapper_ids"]}
        assert (await _result(fresh, "get_record", **arguments))["related_summaries"] is None
    finally:
        await fresh.aclose()
    assert "cannot be told" in await _unreadable(bridge, f"odoo://{model}/record/1")
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("related", "between"),
    [
        ("w_id.file_id.res_model", {}),
        ("w_id.res_model", {"res_model": f("char", related="file_id.res_model")}),
        (
            "w_id.model",
            {"model": f("char", related="up_id.model"), "up_id": f("many2one", BETWEEN)},
        ),
        ("w_id.file_id.res_model", None),
        ("w_id.unseen_id.res_model", {}),
    ],
    ids=["over two links", "over a wrapper", "over itself", "between is closed", "unseen link"],
)
@pytest.mark.parametrize("name", ["res_model", "model_name"])
async def test_an_owner_name_that_cannot_be_followed_closes_the_model(
    bridge: Any, odoo: Odoo, related: str, between: dict[str, Any] | None, name: str
) -> None:
    _add(odoo, BETWEEN, {"file_id": f("many2one", ATTACHMENT), **(between or {})}, lambda *_: {})
    if between is None:
        odoo.allowed[BETWEEN] = frozenset()
    if "up_id" in (between or {}):
        odoo.fields[BETWEEN]["res_id"] = f("integer")
    fields = {"w_id": f("many2one", BETWEEN), name: f("char", related=related, store=False)}
    _add(odoo, WRAPPER, fields, lambda i, owner: {"w_id": [i, "w"], name: owner})
    await _is_closed(bridge, odoo, WRAPPER)


@pytest.mark.asyncio
async def test_an_id_is_enough_where_the_name_cannot_be_followed(bridge: Any, odoo: Odoo) -> None:
    fields = {
        "rule_id": f("many2one", CLOSED),
        "model": f("char", related="rule_id.model_name"),
        "res_id": f("many2one_reference"),
    }
    _add(odoo, WRAPPER, fields, lambda i, owner: {"model": owner, "res_id": 1})
    await _only_open_rows(bridge, odoo, WRAPPER)


@pytest.mark.asyncio
@pytest.mark.parametrize("files_are_open", [True, False])
async def test_an_id_does_not_open_a_name_that_leads_through_a_file(
    bridge: Any, odoo: Odoo, files_are_open: bool
) -> None:
    if not files_are_open:
        odoo.allowed[ATTACHMENT] = frozenset()
    _add(odoo, BETWEEN, {"file_id": f("many2one", ATTACHMENT)}, lambda *_: {})
    fields = {
        "w_id": f("many2one", BETWEEN),
        "res_model": f("char", related="w_id.file_id.res_model"),
        "res_id": f("many2one_reference", related="w_id.file_id.res_id"),
    }
    _add(odoo, WRAPPER, fields, lambda i, owner: {"w_id": [i, "w"], "res_model": owner})
    await _is_closed(bridge, odoo, WRAPPER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "related"),
    [
        ("x.template", "model_id.model"),
        ("x.template", "plan_id.model_id.model"),
        ("x.template", "plan_id.kind"),
        ("website.page", "view_id.model"),
        ("website.controller.page", "view_id.model"),
        ("ir.cron", "server_id.model_name"),
        ("mail.activity.plan.template", "closed_plan_id.res_model"),
    ],
)
async def test_a_setting_about_a_model_stays_open(
    bridge: Any, odoo: Odoo, model: str, related: str
) -> None:
    odoo.allowed[IR_MODEL] = frozenset()  # usually so
    _add(odoo, BETWEEN, {"model_id": f("many2one", IR_MODEL), "kind": f("char")}, lambda *_: {})
    fields = {
        "model_id": f("many2one", IR_MODEL),
        "plan_id": f("many2one", BETWEEN),
        **{n: f("many2one", CLOSED) for n in ("view_id", "server_id", "closed_plan_id")},
        "model": f("char", related=related),
    }
    _add(odoo, model, fields, lambda i, owner: {"model": owner})
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert found["total"] == len(OWNER_OF)
    await _result(bridge, "get_record", model=model, record_id=CLOSED_ROW, fields=["name"])


# ---- what a caller is told ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_note_on_left_out_rows_is_always_the_same(bridge: Any, odoo: Odoo) -> None:
    notes = set()
    for domain in ([], [["name", "=", "row 1"]], [["name", "=", SECRET]], [["id", "=", 999]]):
        for tool in ("search_records", "aggregate_records"):
            found = await _result(bridge, tool, model=ATTACHMENT, domain=domain)
            notes.add(found["note"].split("fields. ")[-1])
    (note,) = notes
    assert "models this connection may not read" in note
    assert "attached to messages or files" in note
    assert "list_record_attachments" in note
    for uri in ("count", "search"):
        assert note in (await bridge.read_resource(f"odoo://ir.attachment/{uri}")).text
        assert note not in (await bridge.read_resource(f"odoo://res.partner/{uri}")).text
    found = await _result(bridge, "search_records", model=PARTNER, fields=["name"])
    assert found["note"] is None
    listed = await _result(bridge, "list_record_attachments", model=PARTNER, record_id=1)
    assert note not in (listed["note"] or "")


@pytest.mark.asyncio
async def test_an_owner_named_in_the_domain_needs_no_grouping(bridge: Any, odoo: Odoo) -> None:
    for owner, rows in ((PARTNER, [OPEN_ROW]), (CLOSED, []), (NO_READ, []), ("no model", [])):
        for joined in ([], ["&"]):
            domain = [*joined, ["model", "=", owner], ["id", "!=", 0]]
            found = await _result(
                bridge, "search_records", model=MESSAGE, domain=domain, fields=["name"]
            )
            assert ([r["id"] for r in found["records"]], found["total"]) == (rows, len(rows))
    assert odoo.sent("formatted_read_group") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain",
    [
        ["|", ["model", "=", PARTNER], ["id", "!=", 0]],
        ["!", ["model", "=", CLOSED]],
        [["model", "!=", CLOSED]],
        [["model", "in", [PARTNER, READ_ONLY]]],
    ],
    ids=["or", "not", "unequal", "in"],
)
async def test_a_domain_that_leaves_the_owner_open_is_grouped(
    bridge: Any, odoo: Odoo, domain: list[Any]
) -> None:
    found = await _result(bridge, "search_records", model=MESSAGE, domain=domain, fields=["name"])
    assert {OPEN_ROW, READ_ONLY_ROW} <= {r["id"] for r in found["records"]} <= set(VISIBLE)
    assert len(odoo.sent("formatted_read_group")) == 1


# ---- texts of an AI ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["ai.agent.source", "ai.embedding"])
async def test_the_texts_an_ai_was_given_are_closed(bridge: Any, odoo: Odoo, model: str) -> None:
    fields = {"attachment_id": f("many2one", ATTACHMENT), "content": f("text")}
    _add(odoo, model, fields, lambda i, owner: {"attachment_id": [i, "file"], "content": SECRET})
    odoo.fields[PARTNER] |= {
        "text_ids": f("one2many", model, relation_field="partner_id"),
        "text_id": f("many2one", model),
    }
    odoo.rows[PARTNER][1] |= {"text_ids": [1], "text_id": False}
    one = {"model": model, "record_id": 1}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_records", {"model": model}),
        ("aggregate_records", {"model": model}),
        ("get_record", one),
        ("get_fields", {"model": model}),
        ("create_record", {"model": model, "values": {"name": "x"}}),
        ("create_records", {"model": model, "records": [{"name": "x"}]}),
        ("update_record", {**one, "values": {"name": "x"}}),
        ("update_records", {"model": model, "record_ids": [1], "values": {"name": "x"}}),
        ("delete_record", one),
        ("post_message", {**one, "body": "x"}),
        ("list_record_attachments", one),
        ("upload_attachment", {**one, "name": "x.txt", "data": "eA=="}),
        ("read_attachment", {"uri": f"odoo://{model}/record/1/content"}),
        ("search_records", {"model": PARTNER, "domain": [["text_ids.content", "ilike", "T"]]}),
        ("search_records", {"model": PARTNER, "domain": [["text_id", "ilike", "T"]]}),
        ("aggregate_records", {"model": PARTNER, "groupby": ["text_ids"]}),
        ("aggregate_records", {"model": PARTNER, "groupby": ["text_id.content"]}),
    ]
    for command in ([0, 0, {"name": "x"}], [1, 1, {"name": "x"}], [2, 1]):
        values = {"text_ids": [command]}
        calls.append(("update_record", {"model": PARTNER, "record_id": 1, "values": values}))
    for tool, arguments in calls:
        assert "text taken from files and articles" in await _refusal(bridge, tool, **arguments)
    for uri in ("search", "count", "fields", "record/1", "record/1/content"):
        assert "text taken from files" in await _unreadable(bridge, f"odoo://{model}/{uri}")
    assert not any(m == model for m, _, _ in odoo.sent("search", "read", "fields_get"))
    assert odoo.changes == []
    listed = await _result(bridge, "list_models")
    assert model not in [m["model"] for m in listed["models"]]
    found = await _result(bridge, "get_record", model=PARTNER, record_id=1, fields=["text_ids"])
    assert found["related_summaries"] is None
    _file_of(odoo, model, 1)
    text = await _refusal(bridge, "read_attachment", attachment_id=OPEN_ROW)
    assert f"belongs to '{model}'" in text
