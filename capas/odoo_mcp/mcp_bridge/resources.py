"""The `odoo://` resources: the same data as the tools, as text to read.

Their texts are laid out as they always were, since oc8 and saved prompts read
them. Each goes through the same checks as the tool that gives the same data.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mcp_bridge.arguments import check_record_id
from mcp_bridge.attachments import (
    ATTACHMENT_URI,
    FIELD_URI,
    UNKNOWN_TYPE,
    File,
    as_text,
    is_text,
    read_field,
    read_file,
)
from mcp_bridge.backend import Backend
from mcp_bridge.errors import OdooRefused
from mcp_bridge.fields import (
    BOOKKEEPING,
    MAX_DEFAULT_FIELDS,
    RELATIONAL,
    TO_MANY,
    Definitions,
    Selection,
    as_definitions,
    default_fields,
    unexpected_answer,
)
from mcp_bridge.owners import LEFT_OUT, owner_limits
from mcp_bridge.reads import DEFAULT_RECORDS, MAX_SELECTION, read_record, search_records
from mcp_bridge.related import readable_fields
from mcp_bridge.stored import not_writable

TEXT_TYPE = "text/plain"
MAX_HELP = 100
#: How many ids a record's list of linked records is written out with.
MAX_LINKED = 100
#: `list_resource_templates` names some models as examples, not all of them.
SHOWN_MODELS = 10

_MODEL_URI = re.compile(r"odoo://([a-z0-9_.]+)/(search|count|fields)", re.ASCII)
_RECORD_URI = re.compile(r"odoo://([a-z0-9_.]+)/record/([0-9]{1,10})", re.ASCII)


class UnknownResource(OdooRefused):
    """No resource has this address."""


@dataclass(frozen=True, slots=True)
class Content:
    """`text`, or `blob` as base64."""

    mimetype: str
    text: str | None = field(default=None, repr=False)
    blob: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Template:
    uri: str
    name: str
    description: str
    parameters: dict[str, str]
    example: str
    note: str | None = None
    mimetype: str = TEXT_TYPE


_MODEL = "Technical name of the model, such as res.partner"
_RECORD = "The record's id, a number"
TEMPLATES = (
    Template(
        "odoo://{model}/record/{record_id}",
        "record",
        "One record as text, with its most useful fields",
        {"model": _MODEL, "record_id": _RECORD},
        "odoo://res.partner/record/10",
    ),
    Template(
        "odoo://{model}/search",
        "search",
        f"The first {DEFAULT_RECORDS} records of a model, by id and name",
        {"model": _MODEL},
        "odoo://res.partner/search",
        "It cannot be filtered. The search_records tool can.",
    ),
    Template(
        "odoo://{model}/count",
        "count",
        "How many records a model has",
        {"model": _MODEL},
        "odoo://res.partner/count",
        "It counts everything. To count some of it, use aggregate_records with a domain.",
    ),
    Template(
        "odoo://{model}/fields",
        "fields",
        "The fields of a model, grouped by type, with their labels",
        {"model": _MODEL},
        "odoo://res.partner/fields",
    ),
    Template(
        "odoo://{model}/record/{record_id}/{field}",
        "record_field",
        "The image or file that a binary field of a record holds",
        {"model": _MODEL, "record_id": _RECORD, "field": "Name of the field, such as image_128"},
        "odoo://res.partner/record/10/image_128",
        mimetype=UNKNOWN_TYPE,
    ),
    Template(
        "odoo://attachment/{attachment_id}",
        "attachment",
        "The content of an attachment",
        {"attachment_id": "The id of the ir.attachment record, a number"},
        "odoo://attachment/42",
        mimetype=UNKNOWN_TYPE,
    ),
)


async def list_resource_templates(backend: Backend) -> dict[str, Any]:
    models = [str(m.get("model")) for m in await backend.models()]
    return {
        "templates": [
            {
                "uri_template": template.uri,
                "description": template.description,
                "parameters": template.parameters,
                "example": template.example,
                "note": template.note,
            }
            for template in TEMPLATES
        ],
        "enabled_models": models[:SHOWN_MODELS],
        "total_models": len(models),
        "note": (
            "These addresses take no parameters after a question mark. To filter, sort, page or "
            "choose fields, use search_records and get_record. enabled_models shows the first "
            f"{SHOWN_MODELS} models; list_models names all of them."
        ),
    }


async def read_resource(backend: Backend, uri: str) -> Content:
    if found := ATTACHMENT_URI.fullmatch(uri):
        return _file(await read_file(backend, int(found[1])))
    if found := FIELD_URI.fullmatch(uri):
        return _file(await read_field(backend, found[1], int(found[2]), found[3]))
    if found := _RECORD_URI.fullmatch(uri):
        return Content(TEXT_TYPE, await _record(backend, found[1], int(found[2])))
    if found := _MODEL_URI.fullmatch(uri):
        write = {"search": _search, "count": _count, "fields": _fields}[found[2]]
        return Content(TEXT_TYPE, await write(backend, found[1]))
    raise UnknownResource(f"Unknown resource: {uri}")


def _file(file: File) -> Content:
    if file.data is None:
        raise OdooRefused(file.missing)
    if is_text(file.mimetype) and (text := as_text(file.data)) is not None:
        return Content(file.mimetype, text)
    return Content(file.mimetype, blob=base64.b64encode(file.data).decode("ascii"))


# ---- texts -------------------------------------------------------------------


def _heading(title: str, *more: str, width: int = 60) -> list[str]:
    return ["=" * width, title, *more, "=" * width]


async def _count(backend: Backend, model: str) -> str:
    await backend.check_access(model, "read")
    limits = await owner_limits(backend, model, [], {})
    domain = limits.condition if limits else []
    total = await backend.call(model, "search_count", [domain], {}, write=False)
    if not isinstance(total, int) or isinstance(total, bool):
        raise unexpected_answer()
    lines = _heading(f"Count Result: {model}")
    lines += ["Search criteria: All records", "", f"Total count: {total} record(s)"]
    return "\n".join([*lines, *(["", f"Note: {LEFT_OUT}"] if limits else [])])


async def _search(backend: Backend, model: str) -> str:
    found = await search_records(backend, model, fields=["display_name"])
    records, total = found["records"], found["total"]
    lines = _heading(f"Search Results: {model}")
    note = ["", f"Note: {found['note']}"] if found["note"] else []
    if not records:
        return "\n".join([*lines, "No records found.", *note])
    lines.append(f"Page 1 of {-(-total // DEFAULT_RECORDS)}")
    lines += [f"Showing records 1-{len(records)} of {total}", ""]
    for number, record in enumerate(records, 1):
        lines += [f"[{number}] ID {record['id']}: {record.get('display_name') or 'no name'}", ""]
    lines.append("")
    if total > DEFAULT_RECORDS:
        lines += [
            "Navigation:",
            f"→ Next page: use the search_records tool with offset={DEFAULT_RECORDS}, "
            f"limit={DEFAULT_RECORDS}",
            "",
        ]
    return "\n".join([*lines, "Dataset Summary:", f"Total records: {total}", *note])


async def _fields(backend: Backend, model: str) -> str:
    await backend.check_access(model, "read")
    attributes = ["type", "string", "required", "readonly", "relation", "selection", "help"]
    query = {"attributes": attributes}
    defs = as_definitions(await backend.call(model, "fields_get", [], query, write=False))
    if backend.guards_related:
        shown = await readable_fields(backend, model)
        fixed = await not_writable(backend, model, shown)
        defs = {
            name: entry | {"readonly": True} if name in fixed else entry
            for name, entry in defs.items()
            if name in shown
        }
    by_type: dict[str, list[str]] = {}
    for name in sorted(defs):
        by_type.setdefault(str(defs[name].get("type")), []).append(name)
    lines = [*_heading(f"Field Definitions: {model}"), f"Total fields: {len(defs)}", ""]
    for kind in sorted(by_type):
        lines += ["", f"{kind.upper()} Fields ({len(by_type[kind])}):", "-" * 30]
        for name in by_type[kind]:
            lines += ["", f"{name}:", *_described(defs[name])]
    return "\n".join(lines)


def _described(definition: Mapping[str, Any]) -> list[str]:
    lines = [
        f"  Label: {definition.get('string') or ''}",
        f"  Required: {bool(definition.get('required'))}",
        f"  Readonly: {bool(definition.get('readonly'))}",
    ]
    if definition.get("relation"):
        lines.append(f"  Related Model: {definition['relation']}")
    choices = definition.get("selection")
    if isinstance(choices, list) and choices:
        shown = [f"{value} ({label})" for value, label in choices[:MAX_SELECTION]]
        if len(choices) > MAX_SELECTION:
            shown.append(f"{len(choices) - MAX_SELECTION} more, see get_fields")
        lines.append(f"  Options: {', '.join(shown)}")
    if text := str(definition.get("help") or ""):
        lines.append(f"  Help: {text[:MAX_HELP]}{'...' if len(text) > MAX_HELP else ''}")
    return lines


async def _record(backend: Backend, model: str, record_id: int) -> str:
    defs = await readable_fields(backend, model)
    check_record_id(record_id)
    names = default_fields(defs)
    links = (n for n in defs if defs[n].get("type") in TO_MANY and defs[n].get("store"))
    names = list(dict.fromkeys([*names, *links]))[:MAX_DEFAULT_FIELDS]
    # Chosen here and not by the caller, so what Odoo cannot compute is left out.
    selection = Selection(list(dict.fromkeys(["id", *names])), "resource", [])
    found = await read_record(backend, model, record_id, selection, defs, {})
    record = found["record"]
    title = record.get("display_name") or record.get("name") or "no name"
    lines = _heading(f"Record: {model}/{record_id}", f"Name: {title}", width=50)
    told = {"id", "name", "display_name", *BOOKKEEPING}
    shown = [name for name in defs if name in record and name not in told]
    plain = [name for name in shown if defs[name].get("type") not in RELATIONAL]
    linked = [name for name in shown if defs[name].get("type") in RELATIONAL]
    if plain:
        lines += ["Fields:", *(f"  {name}: {_value(record[name], defs[name])}" for name in plain)]
    if linked:
        lines.append("Relationships:")
        for name in linked:
            lines += _links(name, record[name], defs)
    if missing := [name for name in names if name not in record]:
        lines += ["", f"Not shown: {', '.join(missing)}"]
        if found["metadata"]:
            lines.append(f"Note: {found['metadata']['note']}")
    return "\n".join(lines)


def _value(value: Any, definition: Mapping[str, Any]) -> str:
    if definition.get("type") == "boolean":
        return "Yes" if value else "No"
    if value is None or value is False or value == "":
        return "Not set"
    return str(value)


def _links(name: str, value: Any, defs: Definitions) -> list[str]:
    if defs[name].get("type") == "many2one":
        named = isinstance(value, list) and len(value) == 2
        return [f"  {name}: {value[1]} (ID {value[0]})" if named else f"  {name}: Not set"]
    if not value:
        return [f"  {name}: No records"]
    lines = [f"  {name}: {len(value)} record(s)"]
    if len(value) <= MAX_LINKED:
        lines.append(
            f"    → View all: use the search_records tool with model='{defs[name]['relation']}', "
            f'domain=[["id", "in", {value}]]'
        )
    else:
        lines.append(f"    → View all: get_record with fields=['{name}'] gives their ids")
    return lines


__all__ = [
    "TEMPLATES",
    "Content",
    "UnknownResource",
    "list_resource_templates",
    "read_resource",
]
