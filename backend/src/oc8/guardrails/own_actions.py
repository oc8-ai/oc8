"""Which of an agent's own actions a tool call is.

Pure: no database, no I/O, no model. A call is an own action exactly when
it carries the own action's signature (`model.OwnAction`): the same
connection, the same tool, and every `match` value at its dotted argument
path. Arguments the own action does not name are allowed.

Matching is deliberately narrower than reading a condition field
(`facts.dig`):

- a path walks through objects only; a list anywhere on the path (a numeric
  part like `ids.0` included) or as the value at its end never matches, so
  a call cannot become an own action by what one element of a list says;
- the value compares type-strict, with no coercion: `7` is not `"7"`,
  `7.0` or `True`, and `True` is not `1`.

What does not match is decided by the generic tool's rules, so a near miss
(`"action_confirm "`, a missing key) can only fall back to them, never
loosen anything. That is also why an own action is no robust ban: a rule
`never` on it stops exactly that call shape, and a slightly different
call of the same tool (another argument spelling, the value in a list) is
not that own action and gets the generic tool's state.

`check` is the static check of an own action against the agent's catalog
(`catalog.ConnectionActions`, the tool's listed `ActionEntry.input_schema`).
Its verdict, with `detail.reason` when it is not `checkable`:

- `pending` `catalog_unknown`: no catalog, or the connection's actions are
  not known; `pending` `schema_unknown`: the tool has no listing in this
  process (a later refresh decides);
- `uncheckable` `unknown_tool`: the connection or the tool is not in the
  catalog;
- `uncheckable` `match_not_in_schema` (`path`, `problem`): a match path the
  call could never carry, so the own action could never fire --
  `not_declared` (the path's root, or a part under an object whose
  properties are listed, is not declared; a listed schema without
  `properties` declares nothing), `through_list` (the path runs through or
  ends on an array, which never matches), `not_an_object` (it runs into a
  declared scalar), `not_in_enum` (the value is not one of the property's
  `enum`, compared type-strict), `wrong_type` (the value's JSON type is
  not the property's) or `overlapping_paths` (one path lies under another,
  `a` and `a.b`: no call carries both; the model refuses these too).

Otherwise `checkable`, with `detail.how` / `detail.how_en` ("Erkannt am
Aufruf ..."). Where the schema says nothing (an object without listed
properties, a property without a type) the path is taken as declared. A
local `$ref` (`#/$defs/<name>`) is followed one level deep: a target that
is itself a `$ref` (a cycle included) says nothing. Any other `$ref`, and
`allOf` / `if` / `then`, are not read, so they leave the path lenient.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from oc8.guardrails.model import JsonScalar, OwnAction, RuleCheck, overlapping_paths

if TYPE_CHECKING:
    from oc8.guardrails.catalog import ConnectionActions

#: Nothing at the path, or a path through a list: never equal to a scalar.
_NO_VALUE = object()


def _at(arguments: Mapping[str, Any], path: str) -> Any:
    """The value at a dotted path through objects only; `_NO_VALUE` when
    the path is missing, runs into a scalar or a list, or ends on a list."""
    node: Any = arguments
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _NO_VALUE
        node = node[part]
    if isinstance(node, list | tuple):
        return _NO_VALUE
    return node


def _equal(expected: Any, actual: Any) -> bool:
    """Type-strict equality: the same type and the same value."""
    return type(expected) is type(actual) and expected == actual


def matches(action: OwnAction, *, connection: str, tool: str, arguments: Mapping[str, Any]) -> bool:
    """Whether a call of `tool` on `connection` with `arguments` is `action`;
    see the module docstring."""
    if action.connection != connection or action.tool != tool:
        return False
    return all(_equal(want, _at(arguments, path)) for path, want in action.match.items())


def matching(
    actions: Sequence[OwnAction], *, connection: str, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str]:
    """The ids of every own action the call is."""
    return frozenset(
        a.id for a in actions if matches(a, connection=connection, tool=tool, arguments=arguments)
    )


# -- the static check -----------------------------------------------------------------


_DEFS_PREFIX = "#/$defs/"


def _resolved(spec: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any]:
    """`spec`, with a local `#/$defs/<name>` `$ref` followed one level deep;
    a target that is itself a `$ref` (a cycle included), or any other
    `$ref`, resolves to an empty spec, which says nothing."""
    ref = spec.get("$ref")
    if ref is None:
        return spec
    if not isinstance(ref, str) or not ref.startswith(_DEFS_PREFIX):
        return {}
    defs = root.get("$defs")
    target = defs.get(ref.removeprefix(_DEFS_PREFIX)) if isinstance(defs, Mapping) else None
    if not isinstance(target, Mapping) or "$ref" in target:
        return {}
    return target


def _types(spec: Mapping[str, Any], root: Mapping[str, Any]) -> frozenset[str]:
    """The JSON types `spec` declares (its `type`, or those of an
    `anyOf`/`oneOf`); empty when it does not say."""
    spec = _resolved(spec, root)
    raw = spec.get("type")
    if isinstance(raw, str):
        return frozenset({raw})
    if isinstance(raw, list):
        return frozenset(t for t in raw if isinstance(t, str))
    found: set[str] = set()
    for key in ("anyOf", "oneOf"):
        options = spec.get(key)
        if not isinstance(options, list):
            continue
        for option in options:
            if not isinstance(option, Mapping):
                return frozenset()  # an option that says nothing: anything goes
            sub = _types(option, root)
            if not sub:
                return frozenset()
            found |= sub
    return frozenset(found)


def _json_type_fits(value: JsonScalar, types: frozenset[str]) -> bool:
    if isinstance(value, bool):
        return "boolean" in types
    if isinstance(value, int):
        return bool({"integer", "number"} & types)
    if isinstance(value, float):
        # Matching is type-strict: a call's integer is never this float.
        return "number" in types
    return "string" in types


def _properties(spec: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """An object spec's listed properties; None when it lists none."""
    props = _resolved(spec, root).get("properties")
    return props if isinstance(props, Mapping) else None


def _path_problem(schema: Mapping[str, Any], path: str, value: JsonScalar) -> str | None:
    """Why no call `schema` describes can carry `value` at `path` (see the
    module docstring), or None."""
    parts = path.split(".")
    # A listed schema without readable `properties` declares no arguments.
    level: Mapping[str, Any] | None = _properties(schema, schema) or {}
    spec: Mapping[str, Any] = {}
    for depth, part in enumerate(parts):
        if depth:
            types = _types(spec, schema)
            if "array" in types and "object" not in types:
                return "through_list"
            if types and "object" not in types:
                return "not_an_object"
            level = _properties(spec, schema)
        if level is None:
            return None  # an object without listed properties: any key
        found = level.get(part)
        if found is None:
            return "not_declared"
        spec = _resolved(found, schema) if isinstance(found, Mapping) else {}
    enum = spec.get("enum")
    if isinstance(enum, list):
        if not any(type(v) is type(value) and v == value for v in enum):
            return "not_in_enum"
        return None
    types = _types(spec, schema)
    if "array" in types and not ({"string", "number", "integer", "boolean"} & types):
        return "through_list"
    if types and not _json_type_fits(value, types):
        return "wrong_type"
    return None


def _signature_text(action: OwnAction, joiner: str) -> str:
    pairs = ", ".join(
        f"{path} = {json.dumps(action.match[path], ensure_ascii=False)}"
        for path in sorted(action.match)
    )
    return f"'{action.tool}' {joiner} {pairs}"


def check(
    action: OwnAction, catalog: Sequence[ConnectionActions]
) -> tuple[RuleCheck, dict[str, Any]]:
    """The own action's static check against `catalog`: (verdict, detail);
    see the module docstring."""
    conn = next((c for c in catalog if c.connection == action.connection), None)
    if not catalog or (conn is not None and not conn.actions):
        return "pending", {"reason": "catalog_unknown"}
    if conn is None:
        return "uncheckable", {"reason": "unknown_tool", "connection": action.connection}
    entry = next((a for a in conn.actions if a.tool == action.tool), None)
    if entry is None:
        return "uncheckable", {"reason": "unknown_tool", "tool": action.tool}
    if not conn.schema_known or entry.input_schema is None:
        return "pending", {"reason": "schema_unknown"}
    overlap = overlapping_paths(action.match)
    if overlap is not None:
        return "uncheckable", {
            "reason": "match_not_in_schema",
            "path": overlap[1],
            "problem": "overlapping_paths",
        }
    for path in sorted(action.match):
        problem = _path_problem(entry.input_schema, path, action.match[path])
        if problem is not None:
            return "uncheckable", {
                "reason": "match_not_in_schema",
                "path": path,
                "problem": problem,
            }
    return "checkable", {
        "how": f"Erkannt am Aufruf {_signature_text(action, 'mit')}",
        "how_en": f"Recognised by the call {_signature_text(action, 'with')}",
    }
