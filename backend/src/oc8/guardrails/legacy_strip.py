"""FROZEN: migration 0163 imports this. Change only with a new migration.

Taking the old guardrail settings out of a narrowing and a definition once
the runtimes read rules, and putting them back.

`strip` reduces each narrowing tool entry to its assignment
(`guardrails.assignment`): `enabled` as the old policy read it (a malformed
entry is off), the login (`connection_id`, `default_connection_id`), and
the rights on -- or, under a personal department's closed frame, the
frame's rights and threshold. Every key the narrowing had stays, switched
off ones included: dropping one would hand the connection back to the
department's frame. Every other narrowing key (`memory`, `kbs`, ...) stays
as it is. The definition loses `autonomy` and `b5_grants`; the rules'
basic setting holds them since migration 0162.

`restore` is the inverse against the stored backup: an entry still as the
strip left it gets its whole old self back; one somebody changed since
keeps its own assignment and gets the old guardrail fields; one that is
new stays as it is. The definition gets back what it lost unless it has
its own value again.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

#: What a stripped entry keeps of its own.
ASSIGNMENT: tuple[str, ...] = ("enabled", "connection_id", "default_connection_id")
_LOGIN: tuple[str, ...] = ("connection_id", "default_connection_id")
#: The definition keys the rules' basic setting replaced.
DEFINITION_KEYS: tuple[str, ...] = ("autonomy", "b5_grants")


def _enabled(raw: Any) -> bool:
    """`ToolPolicy.from_json(strict=False).enabled`, frozen: an entry that
    is no object, or whose usage limits do not parse, is off."""
    if not isinstance(raw, Mapping) or not raw:
        return False
    limits = raw.get("limits")
    if limits is not None:
        if not isinstance(limits, list):
            return False
        for lim in limits:
            if not isinstance(lim, Mapping) or set(lim) - {"tools", "max", "per"}:
                return False
            tools = lim.get("tools")
            if not isinstance(tools, list | tuple) or not tools or any(not str(t) for t in tools):
                return False
            mx = lim.get("max")
            if isinstance(mx, bool) or not isinstance(mx, int) or mx < 0:
                return False
            if str(lim.get("per", "day")) not in ("day", "hour"):
                return False
    return bool(raw.get("enabled", False))


def _tools(narrowing: Mapping[str, Any] | None) -> Mapping[str, Any]:
    tools = (narrowing or {}).get("tools")
    return tools if isinstance(tools, Mapping) else {}


def _entry(raw: Any, frame_policy: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"enabled": _enabled(raw)}
    if isinstance(frame_policy, Mapping):
        entry["read"] = bool(frame_policy.get("read", False))
        entry["modify"] = bool(frame_policy.get("modify", False))
        if frame_policy.get("approval_eur") is not None:
            entry["approval_eur"] = copy.deepcopy(frame_policy["approval_eur"])
    else:
        entry["read"], entry["modify"] = True, True
    if isinstance(raw, Mapping):
        for key in _LOGIN:
            if raw.get(key) is not None:
                entry[key] = copy.deepcopy(raw[key])
    return entry


def strip(
    narrowing: Mapping[str, Any] | None,
    definition: Mapping[str, Any] | None,
    frame: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The narrowing and definition without the old guardrail settings; see
    the module docstring. `frame` is the department's."""
    out_narrowing = copy.deepcopy(dict(narrowing or {}))
    closed = bool(frame) and (frame or {}).get("closed") is True
    frame_tools = _tools(frame)
    if isinstance((narrowing or {}).get("tools"), Mapping):
        out_narrowing["tools"] = {
            key: _entry(raw, frame_tools.get(key) if closed else None)
            for key, raw in _tools(narrowing).items()
        }
    out_definition = {
        k: copy.deepcopy(v) for k, v in (definition or {}).items() if k not in DEFINITION_KEYS
    }
    return out_narrowing, out_definition


def changes(
    narrowing: Mapping[str, Any] | None,
    definition: Mapping[str, Any] | None,
    frame: Mapping[str, Any] | None,
) -> bool:
    """Whether `strip` changes anything."""
    stripped = strip(narrowing, definition, frame)
    return stripped != (dict(narrowing or {}), dict(definition or {}))


def restore(
    narrowing: Mapping[str, Any] | None,
    definition: Mapping[str, Any] | None,
    backup: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """`narrowing` and `definition` with what `strip` took out put back;
    `backup` holds `narrowing`, `definition` (the originals) and
    `stripped_narrowing`. See the module docstring."""
    old_narrowing = backup.get("narrowing") or {}
    old_definition = backup.get("definition") or {}
    old_tools = _tools(old_narrowing)
    stripped_tools = _tools(backup.get("stripped_narrowing"))
    out_narrowing = copy.deepcopy(dict(narrowing or {}))
    if isinstance((narrowing or {}).get("tools"), Mapping):
        tools: dict[str, Any] = {}
        for key, entry in _tools(narrowing).items():
            old = old_tools.get(key, None)
            if key not in old_tools:
                tools[key] = copy.deepcopy(entry)
            elif key in stripped_tools and entry == stripped_tools[key]:
                tools[key] = copy.deepcopy(old)
            elif isinstance(old, Mapping) and isinstance(entry, Mapping):
                merged = {k: copy.deepcopy(v) for k, v in old.items() if k not in ASSIGNMENT}
                merged.update({k: copy.deepcopy(v) for k, v in entry.items() if k in ASSIGNMENT})
                tools[key] = merged
            else:
                tools[key] = copy.deepcopy(entry)
        out_narrowing["tools"] = tools
    out_definition = copy.deepcopy(dict(definition or {}))
    for key in DEFINITION_KEYS:
        if key in old_definition and key not in out_definition:
            out_definition[key] = copy.deepcopy(old_definition[key])
    return out_narrowing, out_definition
