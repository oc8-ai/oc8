"""Nothing a person or the model reads still calls Oscar the Copilot.

Scans every string literal in `oc8` (module, class and function docstrings are
skipped, so route docstrings that surface in OpenAPI are checked by hand) for
the retired names: "Copilot" as prose (also "Copilots", "Copiloten"), "oc8
Assistant" / "oc8-Assistent" and "the (tenant) Assistant". Identifier-like
uses (`copilot:use`, `/copilot`, `copilot_x`) and a few module-level names that
must keep the old wording are spared; so are third-party product names.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import oc8

# "Copilot" as a word, any case ("Copilots", "Copilot-Vorschlag" count), or
# the retired Assistant names. A lowercase `copilot` glued to identifier
# characters (`copilot:use`, `/copilot`, `copilot.x`, `copilot_x`, `a.copilot`)
# or the whole of a space-free string (`"copilot"`, `oc8-external-copilot-x`) is
# an identifier, not prose; a capitalised `Copilot` is always prose.
_PROSE = re.compile(
    r"(?<![\w./])(?:Copilot(?:s|en)?(?!\w)|copilot(?![\w.:/]))"
    r"|oc8[ -]Assist[ae]n|\b[Tt]he (?:tenant )?Assistant\b|\b[Tt]enant Assistant\b"
)
# Other vendors' products really are called Copilot; they are not Oscar.
_THIRD_PARTY = re.compile(r"(?:GitHub|Microsoft(?: 365)?) Copilot")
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
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        names = {t.id for t in targets if isinstance(t, ast.Name)}
        # `__all__` names classes (`CopilotProfile`), which are code.
        if "__all__" in names:
            ids.update(id(c) for c in ast.walk(node))
        # The shipped mission texts and the pre-Oscar name are what an
        # untouched Assistant is recognised (and migrated) by.
        if rel == "agent/assistant.py" and any(
            n.startswith("_LEGACY_") or n == "_PREVIOUS_NAME" for n in names
        ):
            ids.update(id(c) for c in ast.walk(node))
    return ids


def visible_hits(source: str, rel: str) -> list[str]:
    tree = ast.parse(source)
    skip = _docstring_ids(tree) | _allowed_ids(tree, rel)
    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
            and any(
                m.group().startswith("Copilot") or " " in node.value
                for m in _PROSE.finditer(_THIRD_PARTY.sub("", node.value))
            )
        ):
            hits.append(f"{rel}:{node.lineno}: {node.value[:90]!r}")
    return hits


def test_no_visible_copilot_left() -> None:
    hits: list[str] = []
    for path in sorted(_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if not re.search(r"copilot|assistan", text, re.IGNORECASE):
            continue
        hits += visible_hits(text, path.relative_to(_ROOT).as_posix())
    assert not hits, "retired name still visible:\n" + "\n".join(hits)


def test_the_guard_flags_prose_and_spares_code() -> None:
    flagged = [
        'T = "Copilot"',
        'D = {"label": "Copilot"}',
        'X = "x" + "Copilot"',
        'M = "invalid copilot proposal"',
        'M = "the tenant Assistant may"',
        'M = "Copilots can help"',
        'M = "Die Copiloten helfen"',
        'M = "Dein oc8-Assistent"',
        'M = "GitHub Copilot and Copilot"',
    ]
    for src in flagged:
        assert visible_hits(src, "m.py"), src
    spared = [
        '__all__ = ["CopilotProfile"]',
        '"""The Copilot docstring."""',
        'K = "copilot:use"',
        'U = "/api/v1/copilot/notes"',
        'E = "copilot.proposal.applied"',
        'N = "copilot_notes"',
        'G = "oc8-external-copilot-gateway"',
        'P = "oc8.copilot.models"',
        'V = "Works with GitHub Copilot"',
        'V = "Microsoft Copilot or Microsoft 365 Copilot"',
    ]
    for src in spared:
        assert not visible_hits(src, "m.py"), src
