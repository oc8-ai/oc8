"""Record how the pinned `mcp-server-odoo` answers, as contract fixtures.

oc8 replaces that bridge with its own one. This script drives the released
package as a black box, over stdio MCP only, and writes one JSON file per case
to `capas/odoo_mcp/tests/fixtures/bridge_contract/`:

    set -a; . /path/to/.env; set +a
    python scripts/record_odoo_contract.py

It reads ODOO_URL, ODOO_DB, ODOO_LOGIN and ODOO_API_KEY from the environment.
Use a test system: it creates contacts, a contact tag, attachments and internal
notes, all named "oc8 contract <timestamp>", and deletes them when it ends,
also after an error. It never changes a record it did not create, gives its
contacts no email address, and posts internal notes only, so no mail is sent.

Cleaning up uses Odoo's own `/jsonrpc`, not the bridge: the module may forbid
deleting, and the check that nothing is left should not rely on the bridge.
The login therefore needs the right to delete contacts in Odoo itself.

Fixtures are neutral. Url, host, database, login and names are replaced, ids of
own records become 9xxxxx, ids of other records 8xxxxx, dates become days in January 2026,
and every text in a record that this script did not write becomes "<field>".
`res.country` ships with Odoo and is kept as it is. Each file has `tool`,
`arguments`, `result` (the structured result, or the text of an error) and
`is_error`; `content` is added when the content blocks are not simply the
structured result as JSON, and `normalised` says what was shortened. Read the
diff before you commit it. It prints no credential and no answer.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from pathlib import Path
from typing import Any

PACKAGE = "mcp-server-odoo==0.9.0"
OUT = Path(__file__).resolve().parents[1] / "capas/odoo_mcp/tests/fixtures/bridge_contract"
PREFIX = "oc8 contract "
FIXED_STAMP = "20260101-000000"
MISSING = 999999999
PARTNER, TAG, COUNTRY = "res.partner", "res.partner.category", "res.country"
KINDS = {PARTNER: 900001, TAG: 910001, "ir.attachment": 920001, "mail.message": 930001}
ID_KEYS = {"id", "ids", "uri"}
PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R
/Resources<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>endobj
4 0 obj<</Length 46>>stream
BT /F1 12 Tf 20 100 Td (oc8 contract pdf) Tj ET
endstream endobj
trailer<</Root 1 0 R>>
%%EOF
"""
DATE = re.compile(r"\b(20\d\d-\d\d)-\d\d(?:([ T])\d\d:\d\d:\d\d(?:\.\d+)?)?([+-]\d\d:\d\d)?")
# What stands before the id of an own record inside a text.
OWN_ID_BEFORE = r"/|=|\[|\(|, |\bID:? |\bid:? |\b[Rr]ecord |\bparent_path: "
MONTH = re.compile(r"[A-Z][a-z]+ 20\d\d")


class Bridge:
    """The smallest MCP client that can drive a stdio server."""

    def __init__(self, creds: dict[str, str]) -> None:
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        env |= {
            "ODOO_URL": creds["url"],
            "ODOO_DB": creds["db"],
            "ODOO_USER": creds["login"],
            "ODOO_PASSWORD": creds["key"],
            "ODOO_API_KEY": creds["key"],
        }
        # stderr is dropped: the server logs the url and the login there.
        self._process = subprocess.Popen(
            ["uvx", PACKAGE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
        )
        self._answers: queue.Queue[dict[str, Any]] = queue.Queue()
        self._last_id = 0
        threading.Thread(target=self._read, daemon=True).start()
        self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "contract-recorder", "version": "1"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        assert self._process.stdout
        for line in self._process.stdout:
            message = json.loads(line)
            if "id" in message and "method" not in message:
                self._answers.put(message)

    def _send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._last_id += 1
        self._send({"jsonrpc": "2.0", "id": self._last_id, "method": method, "params": params})
        answer = self._answers.get(timeout=180)
        assert answer["id"] == self._last_id
        return answer

    def close(self) -> None:
        self._process.terminate()
        self._process.wait(timeout=20)


class Odoo:
    """Odoo's own API, used only to clean up and to check what was created."""

    def __init__(self, creds: dict[str, str]) -> None:
        self._creds = creds
        self._uid = self._post("common", "login", [creds["db"], creds["login"], creds["key"]])
        if not self._uid:
            raise SystemExit("Odoo refused the login.")

    def _post(self, service: str, method: str, args: list[Any]) -> Any:
        params = {"service": service, "method": method, "args": args}
        body = json.dumps({"jsonrpc": "2.0", "method": "call", "id": 1, "params": params})
        request = urllib.request.Request(
            self._creds["url"].rstrip("/") + "/jsonrpc",
            body.encode(),
            {"Content-Type": "application/json", "User-Agent": "oc8-contract-recorder"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.load(response)
        if "error" in answer:
            raise RuntimeError(f"Odoo refused {method}: {answer['error']['data']['name']}")
        return answer["result"]

    def call(self, model: str, method: str, *args: Any) -> Any:
        head = [self._creds["db"], self._uid, self._creds["key"], model, method, list(args)]
        return self._post("object", "execute_kw", [*head, {"context": {"active_test": False}}])

    def named(self, model: str, prefix: str) -> list[int]:
        return self.call(model, "search", [["name", "=like", prefix + "%"]])


class Neutraliser:
    """Turns answers of a real system into fixtures without its data."""

    def __init__(self, creds: dict[str, str], stamp: str) -> None:
        host = re.sub(r"^https?://", "", creds["url"]).strip("/")
        self.words = [
            (creds["url"].rstrip("/"), "https://odoo.example.com"),
            (host, "odoo.example.com"),
            (host.split(":")[0], "odoo.example.com"),
            (creds["key"], "<api key>"),
            (creds["login"], "user@example.com"),
            (creds["db"], "example_db"),
            (stamp, FIXED_STAMP),
        ]
        self.own: dict[str, dict[int, int]] = {model: {} for model in KINDS}
        self._other: dict[int, int] = {}
        self.texts: set[str] = set()
        # Set for an answer without own records: small ids would match by chance.
        self.keep_ids = False

    def remember(self, model: str, record_id: int) -> None:
        known = self.own[model]
        known.setdefault(record_id, KINDS[model] + len(known))

    def number(self, value: int) -> int:
        if value == MISSING or value <= 1:
            return value
        for known in self.own.values():
            if value in known:
                return known[value]
        return self._other.setdefault(value, 800001 + len(self._other))

    def check(self) -> None:
        ids = [i for known in self.own.values() for i in known]
        if len(ids) != len(set(ids)):
            raise SystemExit("Two own records of different models share an id. Run it again.")

    @staticmethod
    def _date(match: re.Match[str]) -> str:
        """The month a run falls in becomes January, a month's first midnight stays one."""
        midnight = "-01 00:00:00" in match[0]
        month = "2026-01" if match[1] == time.strftime("%Y-%m", time.gmtime()) else "2026-02"
        clock = f"{match[2]}{'00:00:00' if midnight else '12:00:00'}" if match[2] else ""
        return f"{month}-{'01' if midnight else '15'}{clock}{match[3] or ''}"

    def _is_own(self, value: str) -> bool:
        stamp, url = self.words[-1][0], self.words[-7][0]
        return (
            value in self.texts
            or stamp in value
            or value.startswith((url, "odoo://"))
            or bool(DATE.fullmatch(value) or MONTH.fullmatch(value))
        )

    def text(self, value: str) -> str:
        for real, neutral in self.words:
            if real:
                value = re.sub(rf"(?<![A-Za-z0-9]){re.escape(real)}(?![A-Za-z0-9])", neutral, value)
        value = DATE.sub(self._date, value)
        value = MONTH.sub("January 2026", value) if MONTH.fullmatch(value) else value
        value = re.sub(r"\bUser: \d+", "User: 800001", value)
        value = re.sub(r"access_token=[\w-]+", "access_token=<token>", value)
        for known in [] if self.keep_ids else self.own.values():
            for real_id, neutral_id in known.items():
                before = rf"({OWN_ID_BEFORE}){real_id}(?!\d)"
                value = re.sub(before, rf"\g<1>{neutral_id}", value)
        return value

    def walk(self, value: Any, key: str = "", *, record: bool = False) -> Any:
        """`record`: inside a record of a model whose content is not public."""
        is_id = key in ID_KEYS or key.endswith(("_id", "_ids", "_uid"))
        if isinstance(value, dict):
            return {k: self.walk(v, k, record=record) for k, v in value.items()}
        if isinstance(value, list):
            if len(value) == 3 and isinstance(value[0], str) and isinstance(value[1], str):
                return [value[0], value[1], self.walk(value[2], value[0], record=False)]
            if len(value) == 3 and type(value[0]) is int and isinstance(value[2], list):
                # An x2many command such as [6, 0, ids]
                return [value[0], value[1], [self.number(v) for v in value[2]]]
            if len(value) == 2 and type(value[0]) is int and isinstance(value[1], str):
                label = self.text(value[1]) if self._is_own(value[1]) else f"<{key}>"
                return [self.number(value[0]), label]
            if key == "__extra_domain":
                return [self.walk(v) for v in value]
            if record and all(type(v) is int for v in value):
                return [self.number(v) for v in value]
            return [self.walk(v, key, record=record) for v in value]
        if type(value) is int:
            return self.number(value) if is_id else value
        if isinstance(value, str):
            if key == "parent_path":
                return "".join(f"{self.number(int(i))}/" for i in value.split("/") if i)
            return self.text(value) if self._is_own(value) or not record else f"<{key}>"
        return value


class Recorder:
    def __init__(self, bridge: Bridge, neutral: Neutraliser) -> None:
        self.bridge = bridge
        self.neutral = neutral
        self.cases: dict[str, dict[str, Any]] = {}

    def _learn(self, value: Any) -> None:
        """Every text the script sends is its own, so it may stay in a fixture."""
        if isinstance(value, dict | list):
            for item in value.values() if isinstance(value, dict) else value:
                self._learn(item)
        elif isinstance(value, str):
            self.neutral.texts.add(value)

    def _keep(self, case: str, entry: dict[str, Any]) -> None:
        assert case not in self.cases, case
        self.cases[case] = entry

    def tool(self, case: str, tool: str, /, **arguments: Any) -> Any:
        self._learn(arguments)
        answer = self.bridge.request("tools/call", {"name": tool, "arguments": arguments})
        if "error" in answer:
            entry = {"result": answer["error"], "is_error": True, "protocol_error": True}
            self._keep(case, {"tool": tool, "arguments": arguments, **entry})
            return None
        result = answer["result"]
        content, structured = result["content"], result.get("structuredContent")
        texts = [block.get("text") for block in content]
        entry = {"tool": tool, "arguments": arguments}
        if result.get("isError"):
            entry |= {"result": "\n".join(texts), "is_error": True}
        else:
            entry |= {"result": structured, "is_error": False}
            try:
                mirrors = len(texts) == 1 and json.loads(texts[0]) == structured
            except (TypeError, ValueError):
                mirrors = False
            if not mirrors:
                entry["content"] = content
        self._keep(case, entry)
        if not entry["is_error"]:
            self._remember_created(tool, arguments, structured)
        return structured

    def _remember_created(self, tool: str, arguments: dict[str, Any], result: Any) -> None:
        """Also what a call was expected to refuse, so that it is deleted too."""
        if tool == "upload_attachment":
            self.neutral.remember("ir.attachment", result["attachment_id"])
        elif tool == "post_message":
            self.neutral.remember("mail.message", result["message_id"])
        elif tool in ("create_record", "create_records"):
            for record in result.get("records") or [result["record"]]:
                self.neutral.remember(arguments["model"], record["id"])

    def resource(self, case: str, uri: str) -> None:
        answer = self.bridge.request("resources/read", {"uri": uri})
        failed = "error" in answer
        entry = {"tool": "resources/read", "arguments": {"uri": uri}}
        entry["result"] = answer["error"] if failed else answer["result"]["contents"]
        self._keep(case, {**entry, "is_error": failed})

    def neutral_cases(self) -> dict[str, dict[str, Any]]:
        self.neutral.check()
        out = {}
        for case, entry in self.cases.items():
            given = entry["arguments"]
            target = str(given.get("model") or given.get("uri") or given.get("attachment_id"))
            public = COUNTRY in target
            self.neutral.keep_ids = public or target == "None"
            result = entry["result"]
            if isinstance(result, dict) and not entry["is_error"]:
                shown = {}
                for key, value in result.items():
                    private = not public and key in {"record", "records", "groups"}
                    if public and key in {"record", "records", "groups"}:
                        shown[key] = value
                    else:
                        shown[key] = self.neutral.walk(value, key, record=private)
                result = shown
            else:
                result = self.neutral.walk(result)
            arguments = entry["arguments"]
            if not public:
                arguments = self.neutral.walk(arguments)
            out[case] = {**entry, "arguments": arguments, "result": result}
            for key in ("content", "stored_message"):
                if key in entry:
                    out[case][key] = self.neutral.walk(entry[key])
        return out


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00")
    parts = chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + parts


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def record_reads_of_shipped_data(rec: Recorder) -> None:
    """`res.country` ships with Odoo, so its content can be kept."""
    germany = [["code", "=", "DE"]]
    dach = [["code", "in", ["AT", "CH", "DE"]]]
    code = ["code"]

    def search(case: str, model: str = COUNTRY, **arguments: Any) -> None:
        rec.tool(f"search_records__{case}", "search_records", model=model, **arguments)

    search("normal", domain=germany, fields=["name", "code", "currency_id"])
    search("default_fields", domain=germany)
    search("empty_fields_list", domain=germany, fields=[])
    search("empty_result", domain=[["code", "=", "ZZZ"]], fields=code)
    search("order_and_offset", domain=dach, fields=code, order="code desc", limit=1, offset=1)
    search("offset_past_the_end", domain=dach, fields=code, limit=10, offset=50)
    search("offset_over_the_cap", domain=dach, fields=code, limit=1, offset=100000)
    search("negative_offset", domain=dach, fields=code, offset=-1)
    search("limit_zero", domain=dach, fields=code, limit=0)
    search("limit_negative", domain=dach, fields=code, limit=-1)
    search("limit_over_the_cap", domain=dach, fields=code, limit=5000)
    search("domain_with_or", domain=["|", ["code", "=", "AT"], ["code", "=", "CH"]], fields=code)
    search("domain_through_a_relation", domain=[["currency_id.name", "=", "CHF"]], fields=code)
    search("context_lang", domain=germany, fields=["name"], context={"lang": "en_US"})
    search("context_unknown_key", domain=germany, fields=code, context={"no_such_key": 1})
    search("unknown_model", model="x_oc8.no_such_model")
    search("model_not_allowed", model="ir.ui.menu", fields=["id"], limit=1)
    search("unknown_field", fields=["code", "no_such_field"], limit=1)
    search("unknown_field_in_domain", domain=[["no_such_field", "=", 1]], limit=1)
    search("unknown_field_in_order", fields=code, order="no_such_field", limit=1)
    search("bad_order", fields=code, order="code sideways", limit=1)
    search("bad_domain_short_condition", domain=[["code"]], fields=code, limit=1)
    search("bad_domain_operator", domain=[["code", "resembles", "DE"]], fields=code, limit=1)
    search("bad_domain_dangling_or", domain=["|", ["code", "=", "DE"]], fields=code, limit=1)
    search("domain_as_text", domain='[["code", "=", "DE"]]', fields=code)
    rec.tool("search_records__missing_model", "search_records", fields=code)
    rec.tool("unknown_tool", "no_such_tool")

    def aggregate(case: str, model: str = COUNTRY, **arguments: Any) -> None:
        rec.tool(f"aggregate_records__{case}", "aggregate_records", model=model, **arguments)

    aggregate("count_only", domain=dach)
    aggregate("grouped", domain=dach, groupby=["currency_id"])
    aggregate(
        "sum_with_order",
        domain=dach,
        groupby=["currency_id"],
        aggregates=["__count", "phone_code:sum"],
        order="phone_code:sum desc",
    )
    aggregate("page_with_more", domain=dach, groupby=["code"], order="code", limit=1, offset=1)
    aggregate("empty_result", domain=[["code", "=", "ZZZ"]], groupby=["currency_id"])
    aggregate("empty_result_ungrouped", domain=[["code", "=", "ZZZ"]])
    aggregate("offset_past_the_end", domain=dach, groupby=["code"], offset=50)
    aggregate("unknown_model", model="x_oc8.no_such_model")
    aggregate("model_not_allowed", model="ir.ui.menu")
    aggregate("unknown_groupby_field", groupby=["no_such_field"])
    aggregate("unknown_aggregate_field", aggregates=["no_such_field:sum"])
    aggregate("bad_operator", aggregates=["phone_code:median"])
    aggregate("bad_domain", domain=[["code"]])

    def fields(case: str, model: str = COUNTRY, **arguments: Any) -> None:
        rec.tool(f"get_fields__{case}", "get_fields", model=model, **arguments)

    fields("default")
    fields("named", field_names=["code", "currency_id", "name_position"])
    fields("all", field_names=["__all__"], attributes=["type"])
    fields("attributes", field_names=["code"], attributes=["type", "help", "store"])
    fields("unknown_field", field_names=["code", "no_such_field"])
    fields("only_unknown_field", field_names=["no_such_field"])
    fields("unknown_attribute", field_names=["code"], attributes=["type", "no_such_attribute"])
    fields("unknown_model", model="x_oc8.no_such_model")
    fields("model_not_allowed", model="ir.ui.menu")

    context = rec.tool("get_current_context__normal", "get_current_context")
    for key, name in (("user_name", "Example User"), ("company_name", "Example Company")):
        if context[key]:
            rec.neutral.words.insert(0, (context[key], name))

    rec.tool("list_resource_templates__normal", "list_resource_templates")
    without_prose(rec.cases["list_resource_templates__normal"])
    rec.tool("list_models__normal", "list_models")
    kept = [PARTNER, TAG, COUNTRY, "account.account"]
    listing = rec.cases["list_models__normal"]
    result = listing["result"]
    models = [m for m in result["models"] if m["model"] in kept]
    listing["result"] = {**result, "models": models}
    for key in ("total", "total_available"):
        assert result[key] == len(result["models"])
        listing["result"][key] = len(models)
    listing["normalised"] = f"models cut to {', '.join(kept)}; both totals set to match"

    rec.resource("resource_count__normal", f"odoo://{COUNTRY}/count")
    rec.resource("resource_fields__normal", f"odoo://{COUNTRY}/fields")
    rec.resource("resource_fields__unknown_model", "odoo://x_oc8.no_such_model/fields")
    rec.resource("resource_fields__model_not_allowed", "odoo://ir.ui.menu/fields")
    rec.resource("resource_search__normal", f"odoo://{COUNTRY}/search")
    rec.resource("resource_search__model_not_allowed", "odoo://ir.ui.menu/search")
    rec.resource("resource__unknown_uri", "odoo://nothing")


def record_own_records(rec: Recorder, odoo: Odoo, name: str) -> None:
    fields = ["name", "ref", "active", "comment", "parent_id", "category_id", "child_ids"]

    # Create
    def create(case: str, model: str = PARTNER, **arguments: Any) -> Any:
        return rec.tool(f"create_record__{case}", "create_record", model=model, **arguments)

    tag = create("tag", TAG, values={"name": f"{name} tag", "color": 5})["record"]["id"]
    values = {"name": name, "is_company": True, "category_id": [[6, 0, [tag]]]}
    main = create("normal", values=values)["record"]["id"]
    archived_values = {"name": f"{name} archived", "active": False}
    archived = create("archived", values=archived_values)["record"]["id"]
    create("empty_values", values={})
    create("unknown_field", values={"name": f"{name} refused", "no_such_field": 1})
    create("bad_value_type", values={"name": f"{name} refused", "parent_id": "text"})
    create("missing_relation", values={"name": f"{name} refused", "parent_id": MISSING})
    create("unknown_model", "x_oc8.no_such_model", values={"name": f"{name} refused"})
    create("model_not_allowed", "ir.ui.menu", values={"name": f"{name} refused"})
    assert not odoo.named(PARTNER, f"{name} refused")

    # Create in bulk
    def bulk(case: str, records: list[Any], model: str = PARTNER) -> Any:
        tool = "create_records"
        return rec.tool(f"{tool}__{case}", tool, model=model, records=records)

    pair = [{"name": f"{name} child {n}", "parent_id": main} for n in (1, 2)]
    children = [record["id"] for record in bulk("normal", pair)["records"]]
    good, bad = {"name": f"{name} bulk good"}, {"name": f"{name} bulk bad"}
    bulk("empty_list", [])
    bulk("one_unknown_field", [good, {**bad, "no_such_field": 1}])
    bulk("one_missing_relation", [good, {**bad, "parent_id": MISSING}])
    bulk("one_empty_record", [good, {}])
    bulk("model_not_allowed", [good], "ir.ui.menu")
    bulk("over_100", [{"name": f"{name} bulk {n}"} for n in range(101)])
    created = odoo.named(PARTNER, f"{name} bulk")
    for case in ("one_unknown_field", "one_missing_relation", "one_empty_record", "over_100"):
        entry = rec.cases[f"create_records__{case}"]
        assert entry["is_error"] and not created, case
        entry["records_created"] = 0
    over = rec.cases["create_records__over_100"]
    over["arguments"] = {**over["arguments"], "records": over["arguments"]["records"][:1]}
    over["normalised"] = "101 records were sent, named 'bulk 0' to 'bulk 100'; the first is shown"

    # Read
    def get(case: str, record_id: int, model: str = PARTNER, **arguments: Any) -> None:
        tool = "get_record"
        rec.tool(f"{tool}__{case}", tool, model=model, record_id=record_id, **arguments)

    get("normal", main, fields=fields)
    get("default_fields", tag, TAG)
    get("all_fields", tag, TAG, fields=["__all__"])
    get("default_fields_contact", main)
    get("all_fields_contact", main, fields=["__all__"])
    rec.tool("get_fields__default_contact", "get_fields", model=PARTNER)
    cut_contact_cases(rec)
    get("empty_values", children[0], fields=["name", "ref", "comment", "category_id", "color"])
    get("archived", archived, fields=["name", "active"])
    get("binary_field_empty", main, fields=["name", "image_1920"])
    get("many_related", main, fields=["child_ids"])
    get("missing_record", MISSING, fields=["name"])
    get("unknown_model", 1, "x_oc8.no_such_model")
    get("model_not_allowed", MISSING, "ir.ui.menu", fields=["id"])
    get("unknown_field", main, fields=["name", "no_such_field"])
    get("record_id_zero", 0, fields=["name"])
    get("record_id_negative", -1, fields=["name"])

    own = [["name", "=like", f"{name}%"]]
    search = {"model": PARTNER, "fields": ["name", "active", "ref"], "order": "id"}
    rec.tool("search_records__archived_left_out", "search_records", domain=own, **search)
    everything = {**search, "context": {"active_test": False}}
    rec.tool("search_records__archived_by_context", "search_records", domain=own, **everything)
    only = [*own, ["active", "=", False]]
    rec.tool("search_records__archived_by_domain", "search_records", domain=only, **search)
    by_tag = [["id", "=", tag]]
    rec.tool(
        "search_records__all_fields", "search_records", model=TAG, domain=by_tag, fields=["__all__"]
    )
    rec.tool(
        "aggregate_records__many2many",
        "aggregate_records",
        model=PARTNER,
        domain=own,
        groupby=["category_id"],
    )
    rec.tool(
        "aggregate_records__by_month",
        "aggregate_records",
        model=PARTNER,
        domain=own,
        groupby=["create_date:month"],
    )

    # Update
    def update(case: str, record_id: int, values: Any, model: str = PARTNER) -> None:
        tool = "update_record"
        rec.tool(f"{tool}__{case}", tool, model=model, record_id=record_id, values=values)

    update("normal", main, {"ref": "oc8 contract ref"})
    update("clear_a_value", main, {"ref": False})
    update("archived", archived, {"ref": "oc8 contract archived"})
    update("empty_values", main, {})
    update("missing_record", MISSING, {"ref": "x"})
    update("unknown_field", main, {"no_such_field": 1})
    update("missing_relation", main, {"parent_id": MISSING})
    update("unknown_model", MISSING, {"name": "x"}, "x_oc8.no_such_model")
    update("model_not_allowed", MISSING, {"name": "x"}, "ir.ui.menu")
    update("operation_not_allowed", MISSING, {"name": "x"}, "account.account")

    # Update in bulk
    def updates(case: str, model: str = PARTNER, **arguments: Any) -> None:
        rec.tool(f"update_records__{case}", "update_records", model=model, **arguments)

    first, second = children
    unchanged = {"ref": "oc8 contract must not be written"}

    def was_written(case: str) -> None:
        refs = odoo.call(PARTNER, "read", children, ["ref"])
        count = sum(r["ref"] == unchanged["ref"] for r in refs)
        rec.cases[f"update_records__{case}"]["records_written"] = count
        odoo.call(PARTNER, "write", children, {"ref": False})

    updates("same_values", record_ids=children, values={"ref": "oc8 contract both"})
    updates(
        "per_record",
        updates=[
            {"id": first, "values": {"ref": "oc8 contract one"}},
            {"id": second, "values": {"ref": "oc8 contract two"}},
        ],
    )
    updates("duplicate_ids", record_ids=[first, first], values={"ref": "oc8 contract twice"})
    updates("archived", record_ids=[archived], values={"ref": "oc8 contract archived bulk"})
    updates("one_missing_record", record_ids=[first, MISSING], values=unchanged)
    was_written("one_missing_record")
    updates(
        "per_record_one_missing",
        updates=[{"id": first, "values": unchanged}, {"id": MISSING, "values": unchanged}],
    )
    was_written("per_record_one_missing")
    updates(
        "per_record_one_unknown_field",
        updates=[
            {"id": first, "values": unchanged},
            {"id": second, "values": {"no_such_field": 1}},
        ],
    )
    was_written("per_record_one_unknown_field")
    updates(
        "per_record_one_missing_relation",
        updates=[
            {"id": first, "values": unchanged},
            {"id": second, "values": {"parent_id": MISSING}},
        ],
    )
    was_written("per_record_one_missing_relation")
    updates(
        "per_record_same_id_twice",
        updates=[
            {"id": first, "values": {"ref": "oc8 contract a"}},
            {"id": first, "values": {"ref": "oc8 contract b"}},
        ],
    )
    updates("per_record_without_values", updates=[{"id": first}])
    updates(
        "both_forms",
        record_ids=[first],
        values=unchanged,
        updates=[{"id": first, "values": unchanged}],
    )
    updates("neither_form")
    updates("ids_without_values", record_ids=[first])
    updates("empty_ids", record_ids=[], values=unchanged)
    updates("empty_updates", updates=[])
    updates("model_not_allowed", "ir.ui.menu", record_ids=[MISSING], values={"name": "x"})
    # Ids that cannot exist, so that nothing is touched should the limit not hold.
    many = list(range(MISSING, MISSING + 101))
    updates("over_100", record_ids=many, values=unchanged)
    rec.cases["update_records__over_100"]["arguments"]["record_ids"] = [MISSING]
    rec.cases["update_records__over_100"]["normalised"] = "101 different ids were sent"
    updates("per_record_over_100", updates=[{"id": i, "values": unchanged} for i in many])
    entry = rec.cases["update_records__per_record_over_100"]
    entry["arguments"]["updates"] = entry["arguments"]["updates"][:1]
    entry["normalised"] = "101 updates with different ids were sent; the first is shown"

    # Messages: internal notes on the own contact, without recipients
    def note(case: str, body: str, record_id: int = main, model: str = PARTNER, **more: Any) -> Any:
        tool = "post_message"
        arguments = {"model": model, "record_id": record_id, "body": body, "subtype": "note"}
        return rec.tool(f"{tool}__{case}", tool, **arguments, **more)

    def read_back(case: str, message: int) -> None:
        # The stored body, as Odoo has it; the search tool shows it the same way.
        wanted = ["body", "message_type", "subject", "is_internal", "attachment_ids"]
        [stored] = odoo.call("mail.message", "read", [message], wanted)
        stored.pop("id")
        rec._learn(stored)
        rec.cases[f"post_message__{case}"]["stored_message"] = stored

    plain = "oc8 contract <b>note</b> & more\nsecond line\n\nthird"
    read_back("plain_text", note("plain_text", plain)["message_id"])
    html = "<p>oc8 contract <b>note</b></p>"
    read_back("html", note("html", html, body_is_html=True, subject=name)["message_id"])
    note("missing_record", "oc8 contract", MISSING)
    note("model_without_chatter", "oc8 contract", tag, TAG)
    note("model_not_allowed", "oc8 contract", MISSING, "ir.ui.menu")
    note("empty_body", "")

    record_attachments(rec, name, main, children[0])

    # Delete
    def delete(case: str, record_id: int, model: str = PARTNER) -> None:
        tool = "delete_record"
        rec.tool(f"{tool}__{case}", tool, model=model, record_id=record_id)

    delete("own_record", children[1])
    delete("missing_record", MISSING)
    delete("unknown_model", MISSING, "x_oc8.no_such_model")
    delete("model_not_allowed", MISSING, "ir.ui.menu")

    rec.resource("resource_record__normal", f"odoo://{TAG}/record/{tag}")
    rec.resource("resource_record__missing_record", f"odoo://{PARTNER}/record/{MISSING}")


def cut_contact_cases(rec: Recorder) -> None:
    """A contact has hundreds of fields, some from modules only this system has,
    and its followers are people. Keep a few standard ones."""
    kept = ["id", "name", "active", "email", "category_id", "child_ids", "image_1920"]
    entry = rec.cases["get_record__all_fields_contact"]
    result = entry["result"]
    entry["result"] = {
        **result,
        "record": {k: result["record"][k] for k in kept},
        "related_summaries": {k: result["related_summaries"][k] for k in kept[4:6]},
    }
    entry["normalised"] = "record and related_summaries cut to a few standard fields"
    entry = rec.cases["get_fields__default_contact"]
    wanted = [*kept, "peppol_eas"]
    fields = [f for f in entry["result"]["fields"] if f["name"] in wanted]
    entry["result"] = {**entry["result"], "fields": fields}
    entry["normalised"] = "fields cut to a few standard ones; total, omitted and note as answered"


def without_prose(entry: dict[str, Any]) -> None:
    """The texts that explain a template are the package's own and are left out."""
    result = entry["result"]
    templates = [
        {
            **template,
            "description": "<description>",
            "parameters": dict.fromkeys(template["parameters"], "<description>"),
            "note": template["note"] and "<note>",
        }
        for template in result["templates"]
    ]
    entry["result"] = {**result, "templates": templates, "note": "<note>"}
    entry["normalised"] = "descriptions and notes replaced"


def record_attachments(rec: Recorder, name: str, main: int, without_files: int) -> None:
    def upload(case: str, data: str, record_id: int = main, model: str = PARTNER, **a: Any) -> Any:
        tool = "upload_attachment"
        a = {"name": f"{name} {case}", **a}
        return rec.tool(f"{tool}__{case}", tool, model=model, record_id=record_id, data=data, **a)

    def uploaded(case: str, data: bytes, **more: Any) -> int:
        return upload(case, _b64(data), **more)["attachment_id"]

    text = uploaded("text", b"oc8 contract text", mimetype="text/plain")
    image = uploaded("image", _png())
    binary = uploaded("binary", bytes(range(16)), mimetype="application/octet-stream")
    pdf = uploaded("pdf", PDF, mimetype="application/pdf")
    long = uploaded("long_text", b"x" * 100_001, mimetype="text/plain")
    rec.cases["upload_attachment__long_text"]["arguments"]["data"] = "<100001 x 'x', base64>"
    upload("data_url", "data:text/plain;base64," + _b64(b"oc8"))
    upload("bad_base64", "not base64!")
    upload("empty_data", "")
    upload("missing_record", _b64(b"oc8"), MISSING)
    upload("model_not_allowed", _b64(b"oc8"), MISSING, "ir.ui.menu")

    def listed(case: str, record_id: int, model: str = PARTNER) -> None:
        tool = "list_record_attachments"
        rec.tool(f"{tool}__{case}", tool, model=model, record_id=record_id)

    listed("normal", main)
    listed("empty_result", without_files)
    listed("missing_record", MISSING)
    listed("unknown_model", MISSING, "x_oc8.no_such_model")
    listed("model_not_allowed", MISSING, "ir.ui.menu")

    def read(case: str, **arguments: Any) -> None:
        rec.tool(f"read_attachment__{case}", "read_attachment", **arguments)

    read("text_by_id", attachment_id=text)
    read("text_by_uri", uri=f"odoo://attachment/{text}")
    read("image", attachment_id=image)
    read("binary", attachment_id=binary)
    read("pdf", attachment_id=pdf)
    read("long_text", attachment_id=long)
    entry = rec.cases["read_attachment__long_text"]
    body = entry["result"]["text"]
    entry["result"] = {**entry["result"], "text": "xxx"}
    if "content" in entry:
        shorten = json.dumps(entry["content"]).replace("x" * len(body), "xxx")
        entry["content"] = json.loads(shorten)
    entry["normalised"] = f"text cut from {len(body)} characters to 3"
    read("missing_record", attachment_id=MISSING)
    read("no_argument")
    read("both_arguments", attachment_id=text, uri=f"odoo://attachment/{text}")
    read("bad_uri", uri="https://example.com/file")
    read("record_uri", uri=f"odoo://{PARTNER}/record/{main}")
    read("empty_binary_field", uri=f"odoo://{PARTNER}/record/{main}/image_1920")
    read("not_a_binary_field", uri=f"odoo://{PARTNER}/record/{main}/name")
    read("unknown_field", uri=f"odoo://{PARTNER}/record/{main}/no_such_field")
    read("model_not_allowed", uri=f"odoo://ir.ui.menu/record/{MISSING}/web_icon_data")

    picture = {"image_1920": _b64(_png())}
    rec.tool(
        "update_record__binary_field",
        "update_record",
        model=PARTNER,
        record_id=main,
        values=picture,
    )
    rec.tool(
        "get_record__binary_field",
        "get_record",
        model=PARTNER,
        record_id=main,
        fields=["name", "image_1920"],
    )
    read("binary_field", uri=f"odoo://{PARTNER}/record/{main}/image_1920")

    rec.resource("resource_attachment__text", f"odoo://attachment/{text}")
    rec.resource("resource_attachment__missing_record", f"odoo://attachment/{MISSING}")
    rec.resource("resource_field__image", f"odoo://{PARTNER}/record/{main}/image_1920")


def tools_list(bridge: Bridge) -> dict[str, Any]:
    """Names, schemas and hints. The package's descriptions are its own prose
    and are left out."""

    def bare(value: Any, *, names: bool = False) -> Any:
        if isinstance(value, dict):
            return {
                k: bare(v, names=k in {"properties", "$defs"})
                for k, v in value.items()
                if names or k not in {"description", "title"}
            }
        return [bare(v) for v in value] if isinstance(value, list) else value

    tools = bridge.request("tools/list", {})["result"]["tools"]
    keys = ("name", "annotations", "inputSchema", "outputSchema")
    templates = bridge.request("resources/templates/list", {})["result"]["resourceTemplates"]
    return {
        "tools": [{k: bare(t[k]) for k in keys if k in t} for t in tools],
        "resource_templates": [
            {k: t[k] for k in ("uriTemplate", "mimeType") if k in t} for t in templates
        ],
    }


def clean_up(odoo: Odoo, neutral: Neutraliser, name: str) -> list[str]:
    """Delete what this run created, and return what is left of it."""
    partners = sorted(set(odoo.named(PARTNER, name)) | set(neutral.own[PARTNER]), reverse=True)
    tags = sorted(set(odoo.named(TAG, name)) | set(neutral.own[TAG]))
    on_partners = [["res_model", "=", PARTNER], ["res_id", "in", partners]]
    files = sorted(
        set(odoo.call("ir.attachment", "search", on_partners))
        | set(odoo.named("ir.attachment", name))
        | set(neutral.own["ir.attachment"])
    )
    about = [["model", "=", PARTNER], ["res_id", "in", partners]]
    messages = sorted(
        set(odoo.call("mail.message", "search", about)) | set(neutral.own["mail.message"])
    )
    # Messages and pictures go with their contact. Children go before parents.
    order = [("ir.attachment", files), (PARTNER, partners), (TAG, tags), ("mail.message", messages)]
    left = []
    for model, ids in order:
        try:
            present = odoo.call(model, "search", [["id", "in", ids]])
            if present:
                odoo.call(model, "unlink", present)
        except (RuntimeError, OSError) as error:
            print(f"Deleting from {model} failed: {type(error).__name__}", file=sys.stderr)
    for model, ids in order:
        found = odoo.call(model, "search", [["id", "in", ids]])
        if model != "mail.message":
            found = sorted({*found, *odoo.named(model, name)})
        left += [f"{model} {i}" for i in found]
    return left


def main() -> int:
    parser = argparse.ArgumentParser(description="Record the Odoo bridge contract.")
    parser.add_argument("--out", type=Path, default=OUT, help="where the fixtures go")
    out: Path = parser.parse_args().out

    names = {"url": "ODOO_URL", "db": "ODOO_DB", "login": "ODOO_LOGIN", "key": "ODOO_API_KEY"}
    missing = [v for v in names.values() if not os.environ.get(v)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)}.")
    creds = {key: os.environ[variable] for key, variable in names.items()}

    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = PREFIX + stamp
    odoo = Odoo(creds)
    neutral = Neutraliser(creds, stamp)
    bridge = Bridge(creds)
    rec = Recorder(bridge, neutral)
    try:
        listing = tools_list(bridge)
        record_reads_of_shipped_data(rec)
        record_own_records(rec, odoo, name)
    finally:
        bridge.close()
        left = clean_up(odoo, neutral, name)
        print("Left on the test system:", ", ".join(left) or "nothing")

    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.json"):
        old.unlink()
    cases = {"tools_list": listing, **rec.neutral_cases()}
    for case, entry in cases.items():
        text = json.dumps(entry, indent=2, ensure_ascii=False)
        (out / f"{case}.json").write_text(text + "\n", encoding="utf-8")
    print(f"{len(cases) - 1} cases written.")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
