"""A connected system that is like no other: the kinds of its records and what happens to
them are words of its own."""

from __future__ import annotations

from pathlib import Path

import pytest

from oc8.config import get_settings
from tests.world.chart import ENTITIES, Chart

#: Entity -> its kind and its data area. Which areas there are is fixed.
FLEET = {
    "firm": ("company", "contacts"),
    "depot": ("depot", "contacts"),
    "van": ("vehicle", "projects"),
    "trip": ("trip", "support"),
    "permit": ("permit", "accounting"),
}
_PLUGIN = """
[plugin]
name = "fleet_mcp"
category = "erp"
label = "Fleet"
version = "1.0.0"
type = "tool_pack"
trust = "first_party"
summary = "A fleet of vans"
permissions = ["mcp:connect", "secrets:use"]
capabilities = ["integration:fleet"]
"""
_LOGIN = """
name = "fleet_login"
display_name = "Fleet"
fields = [
    { key = "url", label = "Address", kind = "url" },
    { key = "password", label = "Password", kind = "password" },
]
"""
_COMMON = 'name = "name"\nchanged = "write_date"\ncreated = "create_date"\n'
_CREATED = '{ what = "created" }'
_FIELDS = '["name", "write_date", "create_date", "state", "firm", "depot", "van"]'
_TOOLS = f"""
[[connections]]
key = "main"
name = "fleet"
transport = "stdio"
server_url = ""
credential_type = "fleet_login"
path_arguments = ["domain", "fields", "order"]
filter_arguments = ["domain"]
sort_arguments = ["order"]
plain_arguments = ["model", "limit", "offset"]
data_areas = {{ {", ".join(f'{name} = "{area}"' for name, (_, area) in FLEET.items())} }}
data_fields = {{ {", ".join(f"{name} = {_FIELDS}" for name in FLEET)} }}

[connections.scopes]
read = ["search_records"]
modify = []

[connections.config]
command = "python"
focus_spec = {{ entity_field = "model" }}

[connections.world]
place = ["url"]
list_tool = "search_records"

[connections.world.page]
entity = "model"
filter = "domain"
fields = "fields"
order = "order"
limit = "limit"
offset = "offset"
size = 100
time_format = "%Y-%m-%d %H:%M:%S"
records = "records"
total = "total"

[connections.world.entities.firm]
kind = "company"
{_COMMON}

[connections.world.entities.depot]
kind = "depot"
{_COMMON}events = [{_CREATED}]

[connections.world.entities.van]
kind = "vehicle"
{_COMMON}status = "state"
open_when = [["state", "!=", "sold"]]
links = [
    {{ field = "depot", kind = "belongs_to", entity = "depot" }},
    {{ field = "firm", kind = "belongs_to", entity = "firm" }},
]
events = [
    {{ what = "closed", field = "state", to = ["sold"] }},
    {{ what = "status_changed", field = "state" }},
    {_CREATED},
]

[connections.world.entities.trip]
kind = "trip"
{_COMMON}status = "state"
links = [{{ field = "van", kind = "concerns", entity = "van" }}]
events = [{{ what = "done", field = "state", to = ["there"] }}]

[connections.world.entities.permit]
kind = "permit"
{_COMMON}status = "state"
open_when = [["state", "=", "asked"]]
links = [{{ field = "firm", kind = "belongs_to", entity = "firm" }}]
events = [{{ what = "won", field = "state", to = ["given"] }}]
"""


async def fleet(chart: Chart, root: Path, monkeypatch: pytest.MonkeyPatch) -> Chart:
    """The system connected beside the shipped one."""
    made = root / "fleet_mcp"
    (made / "credential_types").mkdir(parents=True)
    (made / "plugin.toml").write_text(_PLUGIN)
    (made / "tool_pack.toml").write_text(_TOOLS)
    (made / "credential_types" / "fleet_login.toml").write_text(_LOGIN)
    paths = [*get_settings().capas_path_list, str(root)]
    monkeypatch.setenv("OC8_CAPAS_PATH", ",".join(paths))
    get_settings.cache_clear()
    for entity, of in FLEET.items():
        monkeypatch.setitem(ENTITIES, entity, of)
    await chart.on("fleet")
    # Unlike the other made ones it has several.
    chart.areas["fleet"] = ""
    return chart
