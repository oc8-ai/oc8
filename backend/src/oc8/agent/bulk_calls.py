"""What one tool call stands for when it does more than its name says.

Two things a connection's capa may declare about its tools, as data, so the
core keeps knowing no vendor:

- `bulk_tools`: a tool that does to several records what another tool does to
  one. Every rule, limit and count written for the single tool then holds for
  the bulk tool too: the call is read as the single calls it stands for
  (`bulk_call`).
- `linked_deletes`: how a write's values say "delete that linked record".
  Such a write also has to meet every rule on the delete tool
  (`linked_deletes`).

Both are read off the connection's own config. A connection that declares
neither gets exactly what it got before.

Everything here fails closed: a bulk call whose records cannot be read is
`unclear` (and refused by the gate), and a value this module does not
recognise counts as a delete.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Final

from pydantic import ValidationError

from oc8.agent.tool_semantics import (
    call_entity,
    describe_focus,
    describes_a_record,
    extract_value,
    record_identity,
    record_ids,
)
from oc8.authz.pdp import UsageLimit, merge_limits
from oc8.capas.manifest import BULK_TOOLS, LINKED_DELETES, BulkTool, LinkedDeletes

#: The most records one bulk call may name. More are not read, so not run.
MAX_BULK_RECORDS: Final = 100
#: How deep records may be nested in values; anything deeper counts as a delete.
_MAX_NESTING: Final = 20
#: How many records a live-log line names before it stops.
_NAMED: Final = 3

#: How the reference of a record starts that a call is about to create and that
#: has no id yet (`created_records`).
NEW_RECORD: Final = "new:"

Identity = tuple[str, str]


@dataclass(frozen=True)
class BulkCall:
    """One bulk call as the calls of `single` it stands for, one per record.
    `unclear`: why they could not be read (then `calls` is empty)."""

    single: str
    calls: tuple[dict[str, Any], ...] = ()
    unclear: str = ""


def _seam(config: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
    raw = config.get(name) if isinstance(config, Mapping) else None
    return raw if isinstance(raw, Mapping) else {}


def stands_for(config: Mapping[str, Any] | None, tool: str) -> str | None:
    """The single tool `tool` is the bulk form of, or None."""
    raw = _seam(config, BULK_TOOLS).get(tool)
    single = raw.get("single") if isinstance(raw, Mapping) else None
    return single if isinstance(single, str) and single else None


def _is_id(value: Any) -> bool:
    return isinstance(value, int | str) and not isinstance(value, bool) and value not in ("", 0)


def bulk_call(
    config: Mapping[str, Any] | None, tool: str, arguments: Mapping[str, Any]
) -> BulkCall | None:
    """The single calls a call of `tool` stands for, or None when it is no
    bulk tool. A record named twice by its id counts once.

    Which record a single call names comes from its own entry only. An id
    field (`focus_spec.id_fields`) beside the list would name the same record
    for every entry, and be counted, claimed and checked as one: unclear."""
    single = stands_for(config, tool)
    if single is None:
        return None
    try:
        spec = BulkTool.model_validate(_seam(config, BULK_TOOLS)[tool])
    except ValidationError:
        return BulkCall(single, unclear="the connection does not say how to read them")
    lists = {name for name in (spec.items, spec.ids) if name}
    given = {name: arguments[name] for name in lists if arguments.get(name) is not None}
    if len(given) != 1:
        return BulkCall(single, unclear=f"pass exactly one of {', '.join(sorted(lists))}")
    ((name, records),) = given.items()
    if not isinstance(records, list | tuple) or not records:
        return BulkCall(single, unclear=f"{name} must be a list with at least one entry")
    if len(records) > MAX_BULK_RECORDS:
        return BulkCall(single, unclear=f"{name} may have at most {MAX_BULK_RECORDS} entries")
    shared = {k: v for k, v in arguments.items() if k not in lists}
    raw_ids = _seam(config, "focus_spec").get("id_fields")
    id_fields = {str(f) for f in raw_ids} if isinstance(raw_ids, list | tuple) else set()
    stray = sorted(key for key in id_fields if shared.get(key) is not None)
    if stray:
        return BulkCall(single, unclear=f"{', '.join(stray)} cannot be given beside {name}")
    calls: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        own = _one_record(spec, name, record)
        if own is None or any(key in own and not _is_id(own[key]) for key in id_fields):
            return BulkCall(single, unclear=f"{name}[{index}] has another form than expected")
        if any(shared.get(key) is not None for key in own):
            clash = ", ".join(sorted(key for key in own if shared.get(key) is not None))
            return BulkCall(single, unclear=f"{clash} cannot be given beside {name}")
        call = {**shared, **own}
        if name == spec.items or call not in calls:
            calls.append(call)
    return BulkCall(single, tuple(calls))


def _one_record(spec: BulkTool, name: str, record: Any) -> dict[str, Any] | None:
    """One entry of a bulk call's list as arguments of the single tool."""
    if name == spec.ids:
        return {spec.id_as: record} if _is_id(record) else None
    if not isinstance(record, Mapping):
        return None
    if spec.item_as:
        return {spec.item_as: dict(record)}
    if set(record) != set(spec.item_fields):
        return None
    return {argument: record[key] for key, argument in spec.item_fields.items()}


def single_schema(
    config: Mapping[str, Any] | None, tool: str, schema: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The input schema of the single calls, from the bulk tool's own: which
    condition fields apply to them (None: unknown)."""
    props = schema.get("properties") if schema is not None else None
    if not isinstance(props, Mapping):
        return None
    spec = BulkTool.model_validate(_seam(config, BULK_TOOLS)[tool])
    out = {k: v for k, v in props.items() if k not in (spec.items, spec.ids)}
    item = _array_items(props.get(spec.items))
    if spec.item_as:
        out[spec.item_as] = item
    parts = item.get("properties")
    for key, argument in spec.item_fields.items():
        part = parts.get(key) if isinstance(parts, Mapping) else None
        out[argument] = part if isinstance(part, Mapping) else {}
    return {"type": "object", "properties": out}


def _array_items(prop: Any) -> dict[str, Any]:
    """The schema of a list's entries, also of an optional list's."""
    if not isinstance(prop, Mapping):
        return {}
    for option in (prop, *(prop.get("anyOf") or ())):
        if isinstance(option, Mapping) and isinstance(option.get("items"), Mapping):
            return dict(option["items"])
    return {}


# --------------------------------------------------------- deletes in values


def delete_tool(config: Mapping[str, Any] | None) -> str | None:
    """The tool whose rules a delete inside a write's values also meets."""
    tool = _seam(config, LINKED_DELETES).get("tool")
    return tool if isinstance(tool, str) and tool else None


def linked_deletes(
    config: Mapping[str, Any] | None, tool: str, arguments: Mapping[str, Any]
) -> int:
    """How many commands in the call's values delete linked records, or may:
    whatever is not recognised counts. 0 without the seam."""
    return _deletes(config, tool, arguments)[0]


def _deletes(
    config: Mapping[str, Any] | None, tool: str, arguments: Mapping[str, Any]
) -> tuple[int, int | None]:
    """`linked_deletes`, and how many records that are; None: not known."""
    raw = _seam(config, LINKED_DELETES)
    if not raw:
        return 0, None
    try:
        spec = LinkedDeletes.model_validate(raw)
    except ValidationError:
        return 1, None
    bulk = bulk_call(config, tool, arguments)
    name = spec.arguments.get(tool if bulk is None else bulk.single)
    if name is None:
        return 0, None
    if bulk is not None and bulk.unclear:
        return 1, None
    focus = _focus(config)
    found = 0
    named: list[tuple[str, Any]] = []
    for call in (arguments,) if bulk is None else bulk.calls:
        values = call.get(name)
        if values is None:
            continue
        entity = call_entity(tool, dict(call), focus)
        everywhere = spec.list_fields.get("*", [])
        walk = _Walk(
            spec,
            link_only=frozenset(spec.link_only.get(entity, ())),
            lists=(*everywhere, *spec.list_fields.get(entity, ())),
            nested_lists=tuple(p for names in spec.list_fields.values() for p in names),
            named=named,
        )
        found += walk.values(values, "", 0)
    return found, len(set(named)) if found == len(named) else None


def _focus(config: Mapping[str, Any] | None) -> dict[str, Any] | None:
    spec = _seam(config, "focus_spec")
    return dict(spec) if spec else None


@dataclass(frozen=True)
class _Walk:
    """One walk through the values of one record."""

    spec: LinkedDeletes
    link_only: frozenset[str]
    lists: tuple[str, ...]
    nested_lists: tuple[str, ...]
    #: Gets the field and id of every record a command deletes by name.
    named: list[tuple[str, Any]]

    def values(self, values: Any, path: str, depth: int) -> int:
        if not isinstance(values, Mapping) or depth > _MAX_NESTING:
            return 1
        return sum(
            self.field(str(name), value, f"{path}{name}", depth) for name, value in values.items()
        )

    def field(self, name: str, value: Any, path: str, depth: int) -> int:
        links_only = path in self.link_only
        if isinstance(value, list | tuple):
            if value and all(_is_id(v) and isinstance(v, int) for v in value):
                return 0 if links_only else 1
            return sum(self.command(item, path, links_only, depth) for item in value)
        # Not a list: on a field that holds one, it empties the list or is a
        # form not known here.
        patterns = self.nested_lists if depth else self.lists
        holds_a_list = any(fnmatchcase(name, p) for p in patterns)
        return 1 if holds_a_list and not links_only else 0

    def command(self, item: Any, path: str, links_only: bool, depth: int) -> int:
        if not isinstance(item, list | tuple) or not 1 <= len(item) <= 3:
            return 1
        code = item[0]
        if type(code) is not int:  # true reads as 1 and 2.0 as 2 on the far side
            return 1
        if code in self.spec.nested:
            return self.values(item[2] if len(item) == 3 else None, f"{path}.", depth + 1)
        if code in self.spec.plain or (code in self.spec.unlink and links_only):
            return 0
        if code in self.spec.names_one and len(item) > 1 and _is_id(item[1]):
            self.named.append((path, item[1]))
        return 1


# ------------------------------------------------------------- what it touches


def _calls(
    config: Mapping[str, Any] | None, tool: str, arguments: Mapping[str, Any]
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """The tool and arguments to describe a call by: the single calls of a
    bulk call, else the call itself."""
    bulk = bulk_call(config, tool, arguments)
    return (tool, (dict(arguments),)) if bulk is None else (bulk.single, bulk.calls)


def record_identities(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> tuple[Identity, ...]:
    """Every record the call names (`record_identity`), each once."""
    name, calls = _calls(config, tool, arguments)
    found = (record_identity(name, call, focus_spec) for call in calls)
    return tuple(dict.fromkeys(identity for identity in found if identity is not None))


def created_records(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
    *,
    run_id: uuid.UUID | None,
) -> tuple[Identity, ...]:
    """The records a bulk call creates, which have no id yet, as identities
    to count: stable for the same call in the same run, so repeating a call
    whose answer is replayed counts nothing twice. Empty for a single call."""
    if stands_for(config, tool) is None:
        return ()
    name, calls = _calls(config, tool, arguments)
    digest = hashlib.sha256(
        json.dumps([str(run_id), tool, arguments], sort_keys=True, default=repr).encode()
    ).hexdigest()[:16]
    return tuple(
        (call_entity(name, call, focus_spec) or name, f"{NEW_RECORD}{digest}:{index}")
        for index, call in enumerate(calls)
        if record_identity(name, call, focus_spec) is None
    )


def created_in(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
    *,
    result: str,
    stopped: bool = False,
) -> tuple[Identity, ...]:
    """The records a call that names none has created, by the ids in its result.
    None unless there are as many as the call stands for: then nobody can tell
    which of them are new. `stopped`: a bulk call that failed half way, whose
    result names those it had made."""
    name, calls = _calls(config, tool, arguments)
    entities = {call_entity(name, call, focus_spec) for call in calls}
    ids = record_ids(result, focus_spec)
    as_many = len(ids) <= len(calls) if stopped else len(ids) == len(calls)
    if not as_many or len(entities) != 1 or "" in entities:
        return ()
    return tuple((entity, ref) for entity in entities for ref in ids)


def changed_records(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
    *,
    run_id: uuid.UUID | None,
) -> tuple[Identity, ...]:
    """Every record a write changes, for the counts and claims kept per
    record: the ones it names, and the ones a bulk call creates."""
    return record_identities(tool, arguments, focus_spec, config) + created_records(
        tool, arguments, focus_spec, config, run_id=run_id
    )


def the_record(identities: Sequence[Identity]) -> Identity | None:
    """The one record a call is about; None when it names none, or several."""
    return identities[0] if len(identities) == 1 else None


def describe_call(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> str | None:
    """`describe_focus` for any call: a bulk call is told with the single
    tool's verb, how many records it covers and the first few of them."""
    name, calls = _calls(config, tool, arguments)
    if not calls:
        return None
    first = describe_focus(name, calls[0], focus_spec)
    if first is None or len(calls) == 1:
        return first
    # Without a record named, only the verb and the label are left.
    unnamed = {k: v for k, v in (focus_spec or {}).items() if k not in ("id_fields", "name_path")}
    kind = describe_focus(name, calls[0], unnamed) or ""
    verb, _, label = kind.partition(" ")
    refs = [
        ref
        for call in calls
        if (ref := (describe_focus(name, call, focus_spec) or "").removeprefix(kind).strip())
    ]
    named = ", ".join(refs[:_NAMED]) + (", ..." if len(refs) > _NAMED else "")
    return f"{verb} {len(calls)} x {label}" + (f" ({named})" if named else "")


def names_a_record(
    tool: str,
    arguments: Mapping[str, Any],
    focus_spec: dict[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> bool:
    """`describes_a_record` for any call: a bulk call that names one of them."""
    name, calls = _calls(config, tool, arguments)
    return any(describes_a_record(name, call, focus_spec) for call in calls)


# -------------------------------------------------------- what a person is told


@dataclass(frozen=True)
class CallEffects:
    """What a held call does beyond its name, for the person deciding it."""

    records: int = 0
    total: float | None = None
    #: Some of the records carry no value that could be read.
    partial: bool = False
    deletes: int = 0
    #: How many records these are, where the call says so.
    deleted: int | None = None

    def as_context(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.records:
            out["records"] = self.records
            if self.total is not None:
                out["total"] = round(self.total, 2)
                out["partial"] = self.partial
        if self.deletes:
            out["deletes_linked"] = True
            if self.deleted is not None:
                out["deletes_count"] = self.deleted
        return out

    def sentence(self) -> str:
        said: list[str] = []
        if self.records:
            noun = "record" if self.records == 1 else "records"
            text = f"This one call changes {self.records} {noun}"
            if self.total is not None:
                least = "at least " if self.partial else ""
                text += f" with a total value of {least}{self.total:,.2f}"
            said.append(f"{text}.")
        if self.deletes:
            many = "" if self.deleted is None else f"{self.deleted} "
            noun = "record" if self.deleted == 1 else "records"
            said.append(f"It also deletes {many}linked {noun}.")
        return " ".join(said)


def call_effects(
    config: Mapping[str, Any] | None,
    tool: str,
    arguments: Mapping[str, Any],
    value_spec: Mapping[str, Any] | None = None,
) -> CallEffects:
    """The effects of a call; empty for one that does only what it says.
    `value_spec`: the one the call is gated with (default: the config's)."""
    bulk = bulk_call(config, tool, arguments)
    deletes, deleted = _deletes(config, tool, arguments)
    if bulk is None:
        return CallEffects(deletes=deletes, deleted=deleted)
    spec = dict(value_spec if value_spec is not None else _seam(config, "value_spec"))
    amounts = [extract_value(call, spec) for call in bulk.calls]
    known = [amount for amount in amounts if amount is not None]
    return CallEffects(
        records=len(bulk.calls),
        total=sum(known) if known else None,
        partial=len(known) < len(amounts),
        deletes=deletes,
        deleted=deleted,
    )


# ------------------------------------------------------------------ usage limits


@dataclass(frozen=True)
class CountedLimit(UsageLimit):
    """A limit on a call that counts more than once: it stands for several."""

    cost: int = 1


def _counts(limit: UsageLimit, tool: str) -> bool:
    return tool in limit.tools or ("*" in limit.tools and f"except {tool}" not in limit.tools)


def counted_limits(
    limits_of: Callable[[str], Sequence[UsageLimit]],
    *,
    config: Mapping[str, Any] | None,
    tool: str,
    arguments: Mapping[str, Any],
) -> tuple[UsageLimit, ...]:
    """The usage limits a call counts against, with how often it counts
    (`UsageLimit.cost`). `limits_of` gives the limits on one tool's calls. A
    limit on the single tool counts a bulk call once per record; one on the
    delete tool counts every delete in the values."""
    own = tuple(limits_of(tool))
    bulk = bulk_call(config, tool, arguments)
    deletes = linked_deletes(config, tool, arguments)
    remover = delete_tool(config) if deletes else None
    if bulk is None and remover is None:
        return own
    also = [name for name in (bulk.single if bulk else None, remover) if name is not None]
    out: list[UsageLimit] = []
    for limit in merge_limits(own, *(tuple(limits_of(name)) for name in also)):
        if bulk is not None and _counts(limit, bulk.single):
            cost = max(len(bulk.calls), 1)
        else:
            cost = 1 if _counts(limit, tool) else 0
        if remover is not None and _counts(limit, remover):
            cost += deletes
        out.append(
            CountedLimit(limit.tools, limit.max, limit.per, cost=cost) if cost > 1 else limit
        )
    return tuple(out)
