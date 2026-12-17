"""Nothing a person or the model reads still calls Oscar the Copilot.

Scans every string literal in `oc8` (docstrings excluded) for the retired
names and fails on any not on the short allowlist below.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import oc8

_RETIRED = re.compile(r"Copilot|oc8[ -]Assistan|\b[Tt]he Assistant\b")
_ROOT = Path(oc8.__file__).parent


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _allowed_ids(tree: ast.Module, rel: str) -> set[int]:
    """Constants under a module-level name that must keep the old wording."""
    ids: set[int] = set()
    if rel != "agent/assistant.py":
        return ids
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        names = {t.id for t in targets if isinstance(t, ast.Name)}
        # The shipped mission texts and the pre-Oscar name are what an
        # untouched Assistant is recognised (and migrated) by.
        if any(n.startswith("_LEGACY_") or n == "_PREVIOUS_NAME" for n in names):
            ids.update(id(c) for c in ast.walk(node))
    return ids


def test_no_visible_copilot_left() -> None:
    hits: list[str] = []
    for path in sorted(_ROOT.rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _docstring_ids(tree) | _allowed_ids(tree, rel)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if id(node) in skip or not _RETIRED.search(node.value):
                continue
            # A bare identifier (`__all__` entries naming `CopilotProposal`)
            # is code, not wording.
            if node.value.isidentifier():
                continue
            hits.append(f"{rel}:{node.lineno}: {node.value[:90]!r}")
    assert not hits, "retired name still visible:\n" + "\n".join(hits)
