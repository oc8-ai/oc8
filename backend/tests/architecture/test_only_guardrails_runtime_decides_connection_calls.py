"""Every runtime decides, offers and counts a connection call only through
`oc8.guardrails.runtime`: the in-process engine, the isolated runtime and the
tool gateway cannot drift apart if none of them can reach the old frame
decision on its own.

Only the guardrail layer itself, the PDP it wraps (`oc8.authz`) and the
Copilot's direct access (`b_direct_access`, which decides against the
person's departments, not an agent's rules) may use the old functions."""

from __future__ import annotations

import ast
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "oc8"

#: The old per-call decision, offer, count and posture.
_FORBIDDEN = frozenset({"authorize_tool_call", "offers_tool", "has_usage_limit", "posture"})

_ALLOWED = (
    "guardrails/",
    "authz/",
    "agent/harness/stages/b_direct_access.py",
)


def _uses(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found += [f"{node.lineno}: import {a.name}" for a in node.names if a.name in _FORBIDDEN]
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN:
            # `pdp.authorize_tool_call(...)` reaches it without importing the name.
            found.append(f"{node.lineno}: .{node.attr}")
    return found


def test_only_guardrails_runtime_decides_connection_calls() -> None:
    violations = [
        f"{rel}:{use}"
        for path in sorted(_SOURCE.rglob("*.py"))
        if not (rel := path.relative_to(_SOURCE).as_posix()).startswith(_ALLOWED)
        for use in _uses(path)
    ]
    assert not violations, (
        "decide connection calls through oc8.guardrails.runtime, not the old PDP calls:\n"
        + "\n".join(violations)
    )


def test_the_gate_catches_a_stray_use(tmp_path: Path) -> None:
    """The check itself sees both ways in."""
    stray = tmp_path / "stray.py"
    stray.write_text(
        "from oc8.authz.pdp import authorize_tool_call\n"
        "from oc8.authz import pdp\n"
        "pdp.offers_tool({}, connection_key=None, tool='x', scopes=None)\n",
        encoding="utf-8",
    )
    assert _uses(stray) == ["1: import authorize_tool_call", "3: .offers_tool"]


#: The old autonomy readers, retired with `PUT /agents/{id}/autonomy`: the
#: basic setting of an agent's rules says how far it acts unasked.
_RETIRED = frozenset({"autonomy_of", "autonomy_grants_of"})


def test_nothing_reads_the_old_autonomy() -> None:
    found = []
    for path in sorted(_SOURCE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(_SOURCE).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                found += [f"{rel}:{node.lineno}" for a in node.names if a.name in _RETIRED]
            elif isinstance(node, ast.FunctionDef) and node.name in _RETIRED:
                found.append(f"{rel}:{node.lineno}: def {node.name}")
            elif isinstance(node, ast.Attribute) and node.attr in _RETIRED:
                found.append(f"{rel}:{node.lineno}: .{node.attr}")
    assert not found, "the old autonomy helpers are gone; read the rules:\n" + "\n".join(found)
