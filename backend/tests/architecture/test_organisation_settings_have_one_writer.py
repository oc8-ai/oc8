"""The settings of an organisation are one JSON value. Whoever writes back what they read
before takes away what somebody else wrote meanwhile, and that may be a block. So one place
writes them (`tenants.settings`), under a lock and from what is there then."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_ROOTS = (_REPO / "backend" / "src" / "oc8", _REPO / "capas")
_WRITER = "tenants/settings.py"
#: Something else of that name: what a decision is made with, a copy of its own.
_NOT_THEIRS = {"decide/service.py": "plan.settings"}
_CHANGES = frozenset({"update", "pop", "popitem", "setdefault", "clear", "__setitem__"})
_RAW = re.compile(r"\bupdate\s+\"?organization\"?\s+(as\s+\w+\s+)?set\b", re.IGNORECASE)


def _is_settings(node: ast.AST) -> bool:
    """`x.settings`, or a part of it."""
    while isinstance(node, ast.Subscript):
        node = node.value
    return isinstance(node, ast.Attribute) and node.attr == "settings"


def _targets(node: ast.AST) -> list[ast.expr]:
    found: list[ast.expr] = []
    if isinstance(node, ast.Assign | ast.Delete):
        found = list(node.targets)
    elif isinstance(node, ast.AugAssign | ast.AnnAssign):
        found = [node.target]
    return [
        one
        for target in found
        for one in (target.elts if isinstance(target, ast.Tuple | ast.List) else [target])
    ]


def _writes(node: ast.AST) -> bool:
    if any(_is_settings(target) for target in _targets(node)):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _RAW.search(node.value) is not None
    if not isinstance(node, ast.Call):
        return False
    called = node.func.attr if isinstance(node.func, ast.Attribute) else ast.unparse(node.func)
    if (
        isinstance(node.func, ast.Attribute)
        and called in _CHANGES
        and _is_settings(node.func.value)
    ):
        return True
    if called == "update":
        return any("Organization" in ast.unparse(one) for one in node.args)
    return called in ("setattr", "flag_modified") and any(
        isinstance(one, ast.Constant) and one.value == "settings" for one in node.args
    )


def _writers(root: Path) -> set[str]:
    return {
        f"{path.relative_to(root).as_posix()}:{getattr(node, 'lineno', 0)}"
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _writes(node)
        and [ast.unparse(one) for one in _targets(node)]
        != [_NOT_THEIRS.get(path.relative_to(root).as_posix())]
    }


def test_only_one_place_writes_the_settings_of_an_organisation() -> None:
    found = {one for root in _ROOTS for one in _writers(root)}
    assert any(one.startswith(_WRITER) for one in found)
    assert sorted(one for one in found if not one.startswith(_WRITER)) == []


@pytest.mark.parametrize(
    "line",
    [
        "org.settings = {**org.settings, 'a': 1}",
        "(await db.get(m.Organization, t)).settings = {}",
        "org.settings['a'] = 1",
        "org.settings |= {'a': 1}",
        "org.name, org.settings = 'a', {}",
        "del org.settings['a']",
        "org.settings.update(a=1)",
        "org.settings['a'].pop('b')",
        "setattr(org, 'settings', {})",
        "flag_modified(org, 'settings')",
        "update(m.Organization).values(settings={})",
        "sa.update(Organization.__table__).values(settings={})",
        "text(\"UPDATE organization SET settings = '{}'\")",
    ],
)
def test_the_check_sees_a_stray_write(tmp_path: Path, line: str) -> None:
    (tmp_path / "stray.py").write_text(f"async def f():\n    {line}\n")
    assert _writers(tmp_path) == {"stray.py:2"}


def test_the_check_lets_reading_be(tmp_path: Path) -> None:
    (tmp_path / "reads.py").write_text(
        "a = org.settings['a']\nb = org.settings.get('b')\nsettings = dict(org.settings)\n"
        "settings['a'] = 1\nq = select(m.Organization.settings)\n"
        "update(m.Agent).values(settings=1)\n"
    )
    assert _writers(tmp_path) == set()
