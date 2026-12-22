"""The recorded contract of the bridge oc8's own Odoo bridge replaces.

`scripts/record_odoo_contract.py` writes the fixtures from a real test system.
This repository is public, so these tests also guard what may be in them.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "bridge_contract"
CASES = sorted(p for p in FIXTURES.glob("*.json") if p.stem != "tools_list")
TOOLS = {
    "search_records",
    "get_record",
    "get_fields",
    "get_current_context",
    "list_models",
    "list_resource_templates",
    "aggregate_records",
    "create_record",
    "create_records",
    "update_record",
    "update_records",
    "delete_record",
    "post_message",
    "read_attachment",
    "list_record_attachments",
    "upload_attachment",
}
# The validation error of the recorded server links to its library's docs.
HOSTS = {"odoo.example.com", "example.com", "errors.pydantic.dev"}


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_tools_list_names_every_tool_with_schema_and_hints() -> None:
    tools = _load(FIXTURES / "tools_list.json")["tools"]
    assert {t["name"] for t in tools} == TOOLS
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    assert all({"readOnlyHint", "destructiveHint"} <= t["annotations"].keys() for t in tools)


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_a_case_has_the_agreed_shape(path: Path) -> None:
    case = _load(path)
    assert {"tool", "arguments", "result", "is_error"} <= case.keys()
    extra = {"content", "normalised", "records_created", "records_written", "stored_message"}
    assert case.keys() <= {"tool", "arguments", "result", "is_error", *extra}
    assert isinstance(case["is_error"], bool)
    assert case["result"]


def test_every_tool_has_a_case_that_works() -> None:
    working = {case["tool"] for case in map(_load, CASES) if not case["is_error"]}
    # The module on the recorded system lets nobody delete, for any model.
    assert TOOLS - working == {"delete_record"}
    assert "delete_record" in {_load(path)["tool"] for path in CASES}


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_a_fixture_names_only_example_hosts_and_addresses(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert set(re.findall(r"https?://([^/\s\"'?\\]+)", text)) <= HOSTS
    assert set(re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", text)) <= {"example.com"}
    assert not re.search(r"access_token=(?!<token>)", text)


def test_no_fixture_holds_the_configured_host_database_or_login() -> None:
    """Runs where the recorder's environment is set, so before a commit."""
    names = ("ODOO_URL", "ODOO_DB", "ODOO_LOGIN", "ODOO_API_KEY")
    if not all(os.environ.get(name) for name in names):
        pytest.skip("ODOO_URL, ODOO_DB, ODOO_LOGIN and ODOO_API_KEY are not set")
    host = re.sub(r"^https?://", "", os.environ["ODOO_URL"]).split("/")[0].split(":")[0]
    secret = {"host": host, **{name: os.environ[name] for name in names[1:]}}
    for path in FIXTURES.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        for name, value in secret.items():
            found = re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", text, re.I)
            # The message names no value: it would end up in a log.
            assert found is None, f"{path.name} holds the configured {name}"
