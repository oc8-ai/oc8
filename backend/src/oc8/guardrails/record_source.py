"""Where a record field comes from, at setup: a capa's `record_lookup` seam,
the check path it proposes, the fields a schema names, the field names of a
real record, the chosen field's value, and the real-example test of a check
path (`probe_check_path`, the status refresh's tester).

The seam (`connections.config.record_lookup` of a capa's manifest, read
live from the manifest like `record_url`) says which read tool gives one
record (`read_tool`), how it names the entity and the id (`entity_arg`,
`id_arg`), where the id and the fields sit in its response (`response_id`,
`record_path`), and optionally how to find an example (`example_tool` with
`example_args`, the id at `example_id`) and the entity's fields
(`schema_resource`). The core knows nothing of the system behind it.

Safety properties:

- **A capa's read is its declared read.** On a connection a capa created,
  a check path must read with the seam's `read_tool`, `id_arg` and
  `response_id`, and the entity it reads must be the acting call's own:
  taken from the call's entity field (`focus_spec.entity_field`), or fixed
  with a `call_guard` of the same value on that field, whatever the two
  arguments are called (`seam_problem`; `status` refuses anything else).
  A capa connection without a valid seam reads no record. On a generic
  connection the admin's `read` scope stays the proof (`setup_read`'s gate).
- **Setup shows field names, never the record (owner decision D1).**
  `sample_fields` returns the response's keys and their types and drops
  every value; `record_value` returns only the chosen field's value. The
  example is named by its id only (the default example is searched for its
  id alone). The response text `setup_read` returns never leaves this
  module, is never stored or logged, and a parse failure does not carry it.
- **Evidence is the compared value.** A test keeps, per record condition,
  the read tool, the example's id (at most 64 characters, else it is no
  usable example) and the compared scalar.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.guardrails.catalog import ConnectionActions, FieldOption
from oc8.guardrails.facts import dig
from oc8.guardrails.lookup import ReadRequest, read_request, read_value
from oc8.guardrails.model import (
    ENTITY_PATTERN,
    UI_OPS_BY_TYPE,
    CheckPath,
    FieldRef,
    FieldType,
    GuardrailRule,
)
from oc8.guardrails.setup_read import (
    NO_DATA_ACCESS,
    PERSONAL_LOGIN,
    SetupReadError,
    SetupReadFailed,
    SetupReadRefused,
    may_see_read,
    setup_read,
    setup_read_resource,
)

if TYPE_CHECKING:
    from oc8.guardrails.status import RecordTest

logger = logging.getLogger(__name__)

#: Schema field types offered, and as what; any other type is not offered.
SCHEMA_TYPES: dict[str, FieldType] = {
    "float": "number",
    "monetary": "number",
    "integer": "number",
    "char": "text",
    "text": "text",
    "html": "text",
    "selection": "choice",
    "date": "date",
    "datetime": "date",
    "boolean": "boolean",
}
#: Schema field types that hold money: their values show as amounts.
MONEY_TYPES: Final = frozenset({"monetary"})

#: The most field names one sample lists, and how deep it looks.
MAX_SAMPLE_FIELDS: Final = 200
MAX_SAMPLE_DEPTH: Final = 6
#: The longest example id a test keeps (`status._EVIDENCE_TEXT_MAX`).
_EXAMPLE_ID_MAX: Final = 64
#: An integer example id is a 64-bit id.
_ID_INT_BOUND: Final = 2**63
#: A key the setup sample may show: a field name, never data used as a key
#: (an id, an address). A mapping with any other key is left out whole.
_FIELD_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_ENTITY: Final = "{entity}"
_NO_GUARD = object()

#: Seams already logged as invalid (each once per process).
_LOGGED: set[str] = set()


class RecordLookupSpec(BaseModel):
    """A capa's `record_lookup` seam; see the module docstring."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    read_tool: str = Field(min_length=1)
    entity_arg: str | None = None
    id_arg: str = Field(min_length=1)
    fields_arg: str | None = None
    response_id: str = Field(min_length=1)
    #: Prefix of every field path, e.g. "record".
    record_path: str = Field(min_length=1)
    example_tool: str | None = None
    #: `"{entity}"` stands for the entity read.
    example_args: dict[str, Any] = Field(default_factory=dict)
    example_id: str | None = None
    #: `"{entity}"` stands for the entity read.
    schema_resource: str | None = None
    schema_path: str = ""
    label_key: str = "string"
    type_key: str = "type"

    @model_validator(mode="after")
    def _id_in_the_record(self) -> RecordLookupSpec:
        if self.response_id.rpartition(".")[0] != self.record_path:
            raise ValueError("response_id must sit in the record object (record_path)")
        return self


def lookup_spec(config: Mapping[str, Any] | None) -> RecordLookupSpec | None:
    """The seam in a connection's (manifest) config; None when it has none or
    an invalid one (logged once)."""
    raw = (config or {}).get("record_lookup")
    if raw is None:
        return None
    try:
        return RecordLookupSpec.model_validate(raw)
    except ValidationError:
        key = json.dumps(raw, sort_keys=True, default=repr)
        if key not in _LOGGED:
            _LOGGED.add(key)
            logger.warning("guardrails: an invalid record_lookup seam is ignored")
        return None


def _properties(schema: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    raw = schema.get("properties") if isinstance(schema, Mapping) else None
    return raw if isinstance(raw, Mapping) else None


def proposed_check_path(
    spec: RecordLookupSpec,
    focus_spec: Mapping[str, Any],
    *,
    acting_schema: Mapping[str, Any] | None,
    entity: str | None,
    field: str,
) -> CheckPath | None:
    """The check path reading `field` of the record a call of the acting tool
    (input schema `acting_schema`) names: its id from the first of
    `focus_spec.id_fields` the schema declares, its entity from the call's
    entity field (`entity` None) or fixed to `entity` and guarded on the
    call. None when the schema does not declare what it needs."""
    props = _properties(acting_schema)
    if props is None or not field:
        return None
    ids = focus_spec.get("id_fields")
    id_path = next((str(f) for f in ids or () if str(f) in props), None)
    if id_path is None:
        return None
    from_call: dict[str, str] = {spec.id_arg: id_path}
    fixed: dict[str, Any] = {}
    guard: dict[str, Any] = {}
    if spec.entity_arg is not None:
        entity_field = focus_spec.get("entity_field")
        if not isinstance(entity_field, str) or entity_field not in props:
            return None
        if entity is None:
            from_call[spec.entity_arg] = entity_field
        else:
            fixed[spec.entity_arg] = entity
            guard[entity_field] = entity
    if spec.fields_arg is not None:
        fixed[spec.fields_arg] = [field]
    try:
        return CheckPath(
            read_tool=spec.read_tool,
            from_call=from_call,
            id_arg=spec.id_arg,
            fixed=fixed,
            call_guard=guard,
            response_id=spec.response_id,
            field=f"{spec.record_path}.{field}",
        )
    except ValidationError:
        return None


class NoCheckPath(Exception):
    """Why `base_check_path` has none: `no_record_lookup` (no capa seam, or
    the acting tool declares no id or entity field), `entity_required` (the
    seam names an entity and none was given) or `invalid_field` (a field
    outside the record)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def base_check_path(
    conn: ConnectionActions, tool: str, *, entity: str | None, field: str | None = None
) -> CheckPath:
    """The check path the picker reads a sample and the chosen value with,
    for a call of `tool` on a capa connection with a `record_lookup` seam:
    the entity fixed (and guarded on the call) when the seam names one.
    Without `field` its field is the record object (`record_path`) and the
    seam's field list is left out; with `field` (a full key path in the
    record, as the sample lists it) the field list names its top field.
    Pure: nothing is read. Raises `NoCheckPath`."""
    spec = conn.record_lookup
    acting = next((a for a in conn.actions if a.tool == tool), None)
    if not conn.capa or spec is None or acting is None:
        raise NoCheckPath("no_record_lookup")
    if spec.entity_arg is not None and not entity:
        raise NoCheckPath("entity_required")
    prefix = spec.record_path
    rel = ""
    if field is not None and field != prefix:
        rel = field[len(prefix) + 1 :]
        if not field.startswith(prefix + ".") or not all(rel.split(".")):
            raise NoCheckPath("invalid_field")
    top = rel.split(".")[0] if rel else spec.response_id.rpartition(".")[2]
    cp = proposed_check_path(
        spec,
        conn.focus_spec or {},
        acting_schema=acting.input_schema,
        entity=entity if spec.entity_arg is not None else None,
        field=top,
    )
    if cp is None:
        raise NoCheckPath("no_record_lookup")
    if not rel:
        fixed = {k: v for k, v in cp.fixed.items() if k != spec.fields_arg}
        return cp.model_copy(update={"fixed": fixed, "field": prefix})
    return cp.model_copy(update={"field": f"{prefix}.{rel}"})


def seam_problem(conn: ConnectionActions, cp: CheckPath) -> tuple[str, dict[str, Any]] | None:
    """Why `cp` is not the read the capa of `conn` declares (reason and
    detail), or None; always None on a generic connection. See the module
    docstring."""
    if not conn.capa:
        return None
    spec = conn.record_lookup
    if spec is None or cp.read_tool != spec.read_tool:
        return "read_tool_not_declared", {"read_tool": cp.read_tool}
    if cp.id_arg != spec.id_arg or cp.response_id != spec.response_id:
        return "check_path_not_declared", {}
    # Only the seam's arguments: the record id, the entity, the field list.
    if not set(cp.from_call) <= {spec.id_arg, spec.entity_arg}:
        return "check_path_not_declared", {}
    if not set(cp.fixed) <= {spec.entity_arg, spec.fields_arg}:
        return "check_path_not_declared", {}
    focus = conn.focus_spec or {}
    # The id is the call's own record id, never another argument's.
    ids = focus.get("id_fields")
    own_ids = {str(f) for f in ids} if isinstance(ids, list | tuple) else set()
    if cp.from_call.get(spec.id_arg) not in own_ids:
        return "check_path_not_declared", {}
    if spec.entity_arg is None:
        return None
    entity_field = focus.get("entity_field")
    paired = False
    if isinstance(entity_field, str) and entity_field:
        if spec.entity_arg in cp.from_call:
            paired = cp.from_call[spec.entity_arg] == entity_field
        elif spec.entity_arg in cp.fixed:
            want = cp.fixed[spec.entity_arg]
            got = cp.call_guard.get(entity_field, _NO_GUARD)
            paired = type(got) is type(want) and got == want
    if not paired:
        return "check_path_unguarded", {"argument": spec.entity_arg}
    return None


# -- reading -----------------------------------------------------------------------


class RecordUnusable(Exception):
    """A read answered, but not with the requested record (`reason`: a
    lookup status). Carries nothing of the response."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _connection_entry(
    db: AsyncSession, agent: m.Agent, connection: str
) -> ConnectionActions | None:
    """The connection's catalog entry: whether a capa created it, its seam,
    its focus spec and its actions."""
    from oc8.guardrails.catalog import action_catalog

    found = await action_catalog(db, tenant_id=agent.tenant_id, connections=[connection])
    return found[0] if found else None


def _usable_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) < _ID_INT_BOUND
    return isinstance(value, str) and 0 < len(value) <= _EXAMPLE_ID_MAX


def _put(target: dict[str, Any], path: str, value: Any) -> None:
    node = target
    *parents, last = path.split(".")
    for part in parents:
        child = node.get(part)
        if not isinstance(child, dict):
            child = node[part] = {}
        node = child
    node[last] = value


def usable_entity(value: Any) -> bool:
    """Whether `value` is an entity a person may name (`ENTITY_PATTERN`)."""
    return isinstance(value, str) and ENTITY_PATTERN.fullmatch(value) is not None


def _example_request(
    cp: CheckPath,
    example_id: str | int,
    *,
    entity: str | None = None,
    spec: RecordLookupSpec | None = None,
) -> ReadRequest | None:
    """The read `cp` makes for a call on record `example_id` of the entity
    the check path guards; None when a call cannot be made up from the check
    path alone (its entity comes from each call) and no `entity` was chosen.
    A chosen `entity` is put where the call carries it (the seam's
    `entity_arg`, taken from the call), so the read is the one a call on that
    entity makes; it only picks the example -- a run reads the call's own."""
    call: dict[str, Any] = {}
    for path, value in cp.call_guard.items():
        _put(call, path, value)
    _put(call, cp.from_call[cp.id_arg], example_id)
    if (
        entity is not None
        and usable_entity(entity)
        and spec is not None
        and spec.entity_arg is not None
        and spec.entity_arg in cp.from_call
    ):
        _put(call, cp.from_call[spec.entity_arg], entity)
    req = read_request(cp, call)
    return req if isinstance(req, ReadRequest) else None


def fixed_entity(cp: CheckPath, spec: RecordLookupSpec | None) -> str | None:
    """The entity `cp` reads when the check path fixes it (the seam's
    `entity_arg`); None when it comes from each call or there is no seam."""
    if spec is None or spec.entity_arg is None:
        return None
    found = cp.fixed.get(spec.entity_arg)
    return found if isinstance(found, str) and found else None


def _filled(value: Any, entity: str | None) -> Any:
    """`value` with `"{entity}"` filled in; raises LookupError without one."""
    if isinstance(value, str) and _ENTITY in value:
        if entity is None:
            raise LookupError(_ENTITY)
        return value.replace(_ENTITY, entity)
    if isinstance(value, list):
        return [_filled(v, entity) for v in value]
    if isinstance(value, dict):
        return {k: _filled(v, entity) for k, v in value.items()}
    return value


def _json(output: str) -> Any:
    """The parsed response; `RecordUnusable` without the text (a
    `JSONDecodeError` carries the whole document)."""
    try:
        return json.loads(output)
    except (ValueError, TypeError):
        pass
    raise RecordUnusable("unparseable")


async def _declared_read(
    db: AsyncSession, agent: m.Agent, connection: str, cp: CheckPath
) -> ConnectionActions:
    """The connection's entry; `SetupReadRefused` when the catalog does not
    know the connection or `cp` is not the read its capa declares."""
    entry = await _connection_entry(db, agent, connection)
    if entry is None or seam_problem(entry, cp) is not None:
        raise SetupReadRefused(cp.read_tool)
    return entry


async def _read_example(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    cp: CheckPath,
    example_id: Any,
    member_id: uuid.UUID | None,
    unpinned: bool = False,
    field_names_only: bool = False,
) -> tuple[str, ConnectionActions]:
    """The read's text output and the connection's entry. `unpinned`: read
    without the seam's field list (`fields_arg`), so the system answers with
    its default fields rather than the one the check path compares."""
    if not _usable_id(example_id):
        raise ValueError("example_id must be an integer or a text of 1 to 64 characters")
    entry = await _declared_read(db, agent, connection, cp)
    spec = entry.record_lookup
    if unpinned and spec is not None and spec.fields_arg in cp.fixed:
        # Dropping a fixed read argument keeps the declared read declared.
        cp = cp.model_copy(
            update={"fixed": {k: v for k, v in cp.fixed.items() if k != spec.fields_arg}}
        )
    req = _example_request(cp, example_id)
    if req is None:
        raise RecordUnusable("entity_from_call")
    output = await setup_read(
        db,
        agent,
        member_id=member_id,
        connection=connection,
        tool=req.read_tool,
        arguments=req.arguments,
        field_names_only=field_names_only,
    )
    return output, entry


def _type_of(value: Any) -> FieldType:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str) and _is_date(value):
        return "date"
    return "text"


def _is_date(value: str) -> bool:
    if len(value) < 10:
        return False
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class SampleField:
    """A key of the test response (a dotted path) and its type; never its
    value (D1)."""

    path: str
    #: None when the value does not say (an empty field on a capa
    #: connection: Odoo writes `False` for any empty field), or when the
    #: person may not see the record.
    type: FieldType | None


def _leaves(node: Any, prefix: str, depth: int, out: list[SampleField], *, capa: bool) -> None:
    if len(out) >= MAX_SAMPLE_FIELDS:
        return
    if isinstance(node, Mapping):
        if depth >= MAX_SAMPLE_DEPTH:
            return
        if not all(isinstance(k, str) and _FIELD_NAME.fullmatch(k) for k in node):
            return  # keys that are data, not field names: left out whole (D1)
        for key, child in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            _leaves(child, path, depth + 1, out, capa=capa)
            if len(out) >= MAX_SAMPLE_FIELDS:
                return
    elif isinstance(node, list | tuple):
        if node and depth < MAX_SAMPLE_DEPTH:
            _leaves(node[0], f"{prefix}.0" if prefix else "0", depth + 1, out, capa=capa)
    elif prefix:
        kind: FieldType | None = None if (capa and node is False) else _type_of(node)
        out.append(SampleField(prefix, kind))


async def sample_fields(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    check_path: CheckPath,
    example_id: str | int,
    member_id: uuid.UUID | None,
) -> list[SampleField]:
    """The field names (dotted paths, lists at index 0) and types of record
    `example_id` as `check_path` reads it, from the record object its
    `response_id` sits in; at most `MAX_SAMPLE_FIELDS`, `MAX_SAMPLE_DEPTH`
    deep. A mapping whose keys are not all field names
    (`[A-Za-z_][A-Za-z0-9_]{0,63}`) is left out with everything under it:
    such keys are data. No value, preview or length; nothing stored or
    logged. Raises
    `ValueError` (an unusable example id), `SetupReadRefused` (a read the
    agent or the capa does not allow), `SetupReadFailed` or `RecordUnusable`
    (not that record). Read without the seam's field list, so the system
    answers with its default fields, not only the one the check path
    compares. Somebody who may not see the record (`member_id`) gets the
    names alone: a type says whether the field is empty."""

    async def _read(*, field_names_only: bool) -> tuple[str, ConnectionActions]:
        return await _read_example(
            db,
            agent,
            connection=connection,
            cp=check_path,
            example_id=example_id,
            member_id=member_id,
            unpinned=True,
            field_names_only=field_names_only,
        )

    typed = True
    try:
        output, entry = await _read(field_names_only=False)
    except SetupReadRefused as exc:
        if exc.reason != NO_DATA_ACCESS:
            raise
        typed = False
        output, entry = await _read(field_names_only=True)
    data = _json(output)
    del output
    got_id = dig(data, check_path.response_id.split("."))
    if got_id is None or isinstance(got_id, bool | list | tuple | Mapping):
        raise RecordUnusable("id_mismatch")
    if str(got_id) != str(example_id):
        raise RecordUnusable("id_mismatch")
    record_path = check_path.response_id.rpartition(".")[0]
    record = dig(data, record_path.split(".")) if record_path else data
    out: list[SampleField] = []
    depth = record_path.count(".") + 1 if record_path else 0
    _leaves(record, record_path, depth, out, capa=entry.capa)
    return out if typed else [SampleField(f.path, None) for f in out]


@dataclass(frozen=True)
class RecordValue:
    """The chosen field of the example record; `value` and `type` None when
    it is doubt (missing, empty, not one value)."""

    path: str
    type: FieldType | None
    value: str | int | float | bool | None


async def record_value(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    check_path: CheckPath,
    example_id: str | int,
    member_id: uuid.UUID | None,
    boolean: bool = False,
) -> RecordValue:
    """The value of `check_path.field` of record `example_id`, for the
    signed-in person `member_id`, and nothing else of the response; nothing
    stored or logged. As the lookup reads it:
    an empty field (`False`) is no value unless `boolean` (a boolean
    condition reads it). Raises `ValueError` without a field or a usable
    example id (no read made), else as `sample_fields` -- `RecordUnusable`
    for an answer that is not that record (`id_mismatch`) or no JSON
    (`unparseable`), as the sample answers them."""
    if not check_path.field or not check_path.field.strip():
        raise ValueError("record_value needs the chosen field")
    output, _entry = await _read_example(
        db,
        agent,
        connection=connection,
        cp=check_path,
        example_id=example_id,
        member_id=member_id,
    )
    found, status = read_value(check_path, output, example_id, boolean=boolean)
    del output
    if status in ("id_mismatch", "unparseable"):
        raise RecordUnusable(status)
    value = found.value if found.present else None
    if not isinstance(value, str | int | float | bool):
        return RecordValue(path=check_path.field, type=None, value=None)
    return RecordValue(path=check_path.field, type=_type_of(value), value=value)


@dataclass(frozen=True)
class FieldOptionsRead:
    """`field_options_read`'s answer: the options, how the read went
    (`outcome`: `ok`; `no_schema_resource`, `unknown_tool` or
    `entity_required` when nothing was read; `read_not_allowed`,
    `read_failed`, `unparseable` or `unusable` when the read gave no field
    list) and the schema resource read (None when none was)."""

    options: list[FieldOption]
    outcome: str
    resource: str | None = None


async def field_options_read(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    tool: str,
    entity: str | None,
) -> FieldOptionsRead:
    """`record_field_options` with how the read went, for the audit."""
    entry = await _connection_entry(db, agent, connection)
    spec = entry.record_lookup if entry is not None else None
    if entry is None or spec is None or spec.schema_resource is None:
        return FieldOptionsRead([], "no_schema_resource")
    acting = next((a for a in entry.actions if a.tool == tool), None)
    if acting is None:
        return FieldOptionsRead([], "unknown_tool")
    try:
        uri = _filled(spec.schema_resource, entity)
    except LookupError:
        return FieldOptionsRead([], "entity_required")
    try:
        data = _json(await setup_read_resource(db, agent, connection=connection, uri=uri))
    except SetupReadRefused:
        return FieldOptionsRead([], "read_not_allowed", uri)
    except SetupReadError:
        return FieldOptionsRead([], "read_failed", uri)
    except RecordUnusable:
        return FieldOptionsRead([], "unparseable", uri)
    fields = dig(data, spec.schema_path.split(".")) if spec.schema_path else data
    if not isinstance(fields, Mapping):
        return FieldOptionsRead([], "unusable", uri)
    out: list[FieldOption] = []
    for name, info in fields.items():
        if not isinstance(info, Mapping):
            continue
        schema_type = str(info.get(spec.type_key))
        kind = SCHEMA_TYPES.get(schema_type)
        if kind is None:
            continue
        cp = proposed_check_path(
            spec,
            entry.focus_spec or {},
            acting_schema=acting.input_schema,
            entity=entity,
            field=str(name),
        )
        if cp is None:
            continue
        label = info.get(spec.label_key)
        out.append(
            FieldOption(
                ref=FieldRef(source="record", check_path=cp),
                label=label if isinstance(label, str) and label else str(name),
                type=kind,
                ops=tuple(sorted(UI_OPS_BY_TYPE[kind])),
                money=schema_type in MONEY_TYPES,
            )
        )
    return FieldOptionsRead(out, "ok", uri)


async def record_field_options(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    tool: str,
    entity: str | None,
) -> list[FieldOption]:
    """The record fields a rule on `tool` can compare, from the seam's
    schema resource (labels and types, `SCHEMA_TYPES`), each with the check
    path that reads it; `[]` without a seam, a schema resource or an entity
    for it, or when the schema cannot be read (the picker falls back to
    `sample_fields`). `field_options_read` also says which."""
    found = await field_options_read(db, agent, connection=connection, tool=tool, entity=entity)
    return found.options


# -- the real-example test ----------------------------------------------------------


def _fits(kind: FieldType, value: Any) -> bool:
    """Whether a read value can be compared as a `kind` field."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "number":
        return number
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "date":
        return isinstance(value, str) and _is_date(value)
    if kind == "choice":
        return number or isinstance(value, str)
    return isinstance(value, str)


async def _default_example(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    spec: RecordLookupSpec | None,
    entity: str | None,
    member_id: uuid.UUID | None,
) -> str | int | None:
    """The seam's example: the id of the first record its `example_tool`
    finds for `entity`; None when there is none."""
    if spec is None or spec.example_tool is None or spec.example_id is None:
        return None
    try:
        args = _filled(spec.example_args, entity)
    except LookupError:
        return None
    output = await setup_read(
        db,
        agent,
        member_id=member_id,
        connection=connection,
        tool=spec.example_tool,
        arguments=args,
    )
    found = dig(_json(output), spec.example_id.split("."))
    return found if _usable_id(found) else None


async def probe_check_path(
    db: AsyncSession,
    agent: m.Agent,
    rule: GuardrailRule,
    *,
    member_id: uuid.UUID | None,
    example_id: Any = None,
    entity: Any = None,
) -> RecordTest | None:
    """The real-example test of `rule`'s record conditions (`status`'s
    tester), for the person who asked for it (`member_id`): what they may not
    see fails it (`NO_DATA_ACCESS`), since its outcome tells about a record.
    Per record condition the example (the person's `example_id`,
    else the seam's first record of the entity the check path reads -- for
    a check path whose entity comes from each call, the person's `entity`;
    without one it is `entity_from_call`), one
    `setup_read`, `read_value` and the type fit. A `status.RecordTest`: a
    pass with evidence for every record condition, or the first structural
    failure (`status.TEST_FAILURES`); None when it is worth trying again (a
    failed read, an unparseable answer)."""
    from oc8.guardrails.status import RecordTest

    connection = rule.scope.connection
    records = [(i, c) for i, c in enumerate(rule.conditions) if c.field.source == "record"]
    if connection is None or not records:
        return None
    evidence: list[dict[str, Any]] = []
    examples: dict[str | None, str | int | None] = {}
    try:
        entry = await _connection_entry(db, agent, connection)
        if entry is None:
            return RecordTest(ok=False, reason="refused", evidence=[])
        chosen = entity if usable_entity(entity) else None
        for _index, cond in records:
            cp = cond.field.check_path
            assert cp is not None  # a record field has one (model)
            if seam_problem(entry, cp) is not None:
                return RecordTest(ok=False, reason="refused", evidence=[])
            if _example_request(cp, 1, entity=chosen, spec=entry.record_lookup) is None:
                # The entity comes from each call: no record to test on --
                # known before any condition is read.
                return RecordTest(ok=False, reason="entity_from_call", evidence=[])
        for index, cond in records:
            cp = cond.field.check_path
            assert cp is not None
            spec = entry.record_lookup
            example = example_id
            if example is None:
                reads = fixed_entity(cp, spec) or chosen
                if reads not in examples:
                    examples[reads] = await _default_example(
                        db,
                        agent,
                        connection=connection,
                        spec=spec,
                        entity=reads,
                        member_id=member_id,
                    )
                example = examples[reads]
            if not _usable_id(example):
                return RecordTest(ok=False, reason="no_example", evidence=[])
            req = _example_request(cp, example, entity=chosen, spec=spec)
            if req is None:
                return RecordTest(ok=False, reason="entity_from_call", evidence=[])
            output = await setup_read(
                db,
                agent,
                member_id=member_id,
                connection=connection,
                tool=req.read_tool,
                arguments=req.arguments,
            )
            found, status = read_value(cp, output, example, boolean=cond.type == "boolean")
            del output
            if status == "unparseable":
                return None
            if status != "ok":
                return RecordTest(ok=False, reason=status, evidence=[])
            if not _fits(cond.type, found.value):
                return RecordTest(ok=False, reason="type", evidence=[])
            evidence.append(
                {
                    "index": index,
                    "read_tool": cp.read_tool,
                    "example_id": example,
                    # The entity the example was read as: the chosen one for
                    # a check path that takes it from the call, else the
                    # fixed one (`status` records the tested entities).
                    "entity": fixed_entity(cp, spec) or chosen,
                    "value": found.value,
                    "tested_at": dt.datetime.now(dt.UTC).isoformat(),
                }
            )
    except SetupReadRefused as exc:
        reason = exc.reason if exc.reason in (PERSONAL_LOGIN, NO_DATA_ACCESS) else "refused"
        return RecordTest(ok=False, reason=reason, evidence=[])
    except (SetupReadFailed, RecordUnusable):
        return None
    return RecordTest(ok=True, reason="", evidence=evidence)


async def may_see_evidence(
    db: AsyncSession,
    agent: m.Agent,
    rule: GuardrailRule,
    item: Mapping[str, Any],
    *,
    member_id: uuid.UUID | None,
) -> bool:
    """Whether `member_id` may see the value a passed test compared
    (`probe_check_path`'s evidence `item` of `rule`): the read it came from,
    judged for them now."""
    index = item.get("index")
    if not isinstance(index, int) or not 0 <= index < len(rule.conditions):
        return False
    cp = rule.conditions[index].field.check_path
    if cp is None or rule.scope.connection is None or not _usable_id(item.get("example_id")):
        return False
    entry = await _connection_entry(db, agent, rule.scope.connection)
    req = _example_request(
        cp,
        item["example_id"],
        entity=item.get("entity"),
        spec=entry.record_lookup if entry is not None else None,
    )
    return req is not None and await may_see_read(
        db,
        agent,
        member_id=member_id,
        connection=rule.scope.connection,
        tool=req.read_tool,
        arguments=req.arguments,
    )
