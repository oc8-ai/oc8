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
loosen anything.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from oc8.guardrails.model import OwnAction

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
