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
    UI_OPS_BY_TYPE,
    CheckPath,
    FieldRef,
    FieldType,
    GuardrailRule,
)
from oc8.guardrails.setup_read import (
    SetupReadError,
    SetupReadFailed,
    SetupReadRefused,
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

#: The most field names one sample lists, and how deep it looks.
MAX_SAMPLE_FIELDS: Final = 200
MAX_SAMPLE_DEPTH: Final = 6
#: The longest example id a test keeps (`status._EVIDENCE_TEXT_MAX`).
_EXAMPLE_ID_MAX: Final = 64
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
    if spec.entity_arg is None:
        return None
    entity_field = (conn.focus_spec or {}).get("entity_field")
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
        return True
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


def _example_request(cp: CheckPath, example_id: str | int) -> ReadRequest | None:
    """The read `cp` makes for a call on record `example_id` of the entity
    the check path guards; None when a call cannot be made up from the check
    path alone (its entity comes from each call)."""
    call: dict[str, Any] = {}
    for path, value in cp.call_guard.items():
        _put(call, path, value)
    _put(call, cp.from_call[cp.id_arg], example_id)
    req = read_request(cp, call)
    return req if isinstance(req, ReadRequest) else None


def _entity(cp: CheckPath, spec: RecordLookupSpec | None) -> str | None:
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
) -> ConnectionActions | None:
    """The connection's entry; `SetupReadRefused` when `cp` is not the read
    its capa declares."""
    entry = await _connection_entry(db, agent, connection)
    if entry is not None and seam_problem(entry, cp) is not None:
        raise SetupReadRefused(cp.read_tool)
    return entry


async def _read_example(
    db: AsyncSession, agent: m.Agent, *, connection: str, cp: CheckPath, example_id: Any
) -> str:
    if not _usable_id(example_id):
        raise ValueError("example_id must be an integer or a text of 1 to 64 characters")
    await _declared_read(db, agent, connection, cp)
    req = _example_request(cp, example_id)
    if req is None:
        raise RecordUnusable("guard")
    return await setup_read(
        db, agent, connection=connection, tool=req.read_tool, arguments=req.arguments
    )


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
    type: FieldType


def _leaves(node: Any, prefix: str, depth: int, out: list[SampleField]) -> None:
    if len(out) >= MAX_SAMPLE_FIELDS:
        return
    if isinstance(node, Mapping):
        if depth >= MAX_SAMPLE_DEPTH:
            return
        for key, child in node.items():
            _leaves(child, f"{prefix}.{key}" if prefix else str(key), depth + 1, out)
            if len(out) >= MAX_SAMPLE_FIELDS:
                return
    elif isinstance(node, list | tuple):
        if node and depth < MAX_SAMPLE_DEPTH:
            _leaves(node[0], f"{prefix}.0" if prefix else "0", depth + 1, out)
    elif prefix:
        out.append(SampleField(prefix, _type_of(node)))


async def sample_fields(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    check_path: CheckPath,
    example_id: str | int,
) -> list[SampleField]:
    """The field names (dotted paths, lists at index 0) and types of record
    `example_id` as `check_path` reads it, from the record object its
    `response_id` sits in; at most `MAX_SAMPLE_FIELDS`, `MAX_SAMPLE_DEPTH`
    deep. No value, preview or length; nothing stored or logged. Raises
    `ValueError` (an unusable example id), `SetupReadRefused` (a read the
    agent or the capa does not allow), `SetupReadFailed` or `RecordUnusable`
    (not that record)."""
    output = await _read_example(
        db, agent, connection=connection, cp=check_path, example_id=example_id
    )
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
    _leaves(record, record_path, record_path.count(".") + 1 if record_path else 0, out)
    return out


@dataclass(frozen=True)
class RecordValue:
    """The chosen field of the example record; `value` None when it is
    doubt (missing, not that record, not one value)."""

    path: str
    type: FieldType
    value: str | int | float | bool | None


async def record_value(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    check_path: CheckPath,
    example_id: str | int,
) -> RecordValue:
    """The value of `check_path.field` of record `example_id`, and nothing
    else of the response; nothing stored or logged. Raises `ValueError`
    without a field or a usable example id (no read made), else as
    `sample_fields`."""
    if not check_path.field or not check_path.field.strip():
        raise ValueError("record_value needs the chosen field")
    output = await _read_example(
        db, agent, connection=connection, cp=check_path, example_id=example_id
    )
    # `boolean`: a `False` is shown as a value, as a boolean condition reads it.
    found, _status = read_value(check_path, output, example_id, boolean=True)
    del output
    value = found.value if found.present else None
    if not isinstance(value, str | int | float | bool):
        value = None
    return RecordValue(path=check_path.field, type=_type_of(value), value=value)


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
    `sample_fields`)."""
    entry = await _connection_entry(db, agent, connection)
    spec = entry.record_lookup if entry is not None else None
    if entry is None or spec is None or spec.schema_resource is None:
        return []
    acting = next((a for a in entry.actions if a.tool == tool), None)
    if acting is None:
        return []
    try:
        uri = _filled(spec.schema_resource, entity)
    except LookupError:
        return []
    try:
        data = _json(await setup_read_resource(db, agent, connection=connection, uri=uri))
    except (SetupReadError, RecordUnusable):
        return []
    fields = dig(data, spec.schema_path.split(".")) if spec.schema_path else data
    if not isinstance(fields, Mapping):
        return []
    out: list[FieldOption] = []
    for name, info in fields.items():
        if not isinstance(info, Mapping):
            continue
        kind = SCHEMA_TYPES.get(str(info.get(spec.type_key)))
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
            )
        )
    return out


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
        db, agent, connection=connection, tool=spec.example_tool, arguments=args
    )
    found = dig(_json(output), spec.example_id.split("."))
    return found if _usable_id(found) else None


async def probe_check_path(
    db: AsyncSession, agent: m.Agent, rule: GuardrailRule, *, example_id: Any = None
) -> RecordTest | None:
    """The real-example test of `rule`'s record conditions (`status`'s
    tester): per record condition the example (the person's `example_id`,
    else the seam's first record of the entity the check path reads), one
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
        for index, cond in records:
            cp = cond.field.check_path
            assert cp is not None  # a record field has one (model)
            if entry is not None and seam_problem(entry, cp) is not None:
                return RecordTest(ok=False, reason="refused", evidence=[])
            spec = entry.record_lookup if entry is not None else None
            example = example_id
            if example is None:
                entity = _entity(cp, spec)
                if entity not in examples:
                    examples[entity] = await _default_example(
                        db, agent, connection=connection, spec=spec, entity=entity
                    )
                example = examples[entity]
            if not _usable_id(example):
                return RecordTest(ok=False, reason="no_example", evidence=[])
            req = _example_request(cp, example)
            if req is None:
                return RecordTest(ok=False, reason="no_example", evidence=[])
            output = await setup_read(
                db, agent, connection=connection, tool=req.read_tool, arguments=req.arguments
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
                    "value": found.value,
                    "tested_at": dt.datetime.now(dt.UTC).isoformat(),
                }
            )
    except SetupReadRefused:
        return RecordTest(ok=False, reason="refused", evidence=[])
    except (SetupReadFailed, RecordUnusable):
        return None
    return RecordTest(ok=True, reason="", evidence=evidence)
