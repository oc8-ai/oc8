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
_NAME = r"(\"?\w+\"?\s*\.\s*)?\"?organization\"?"
_RAW = re.compile(
    rf"\bupdate\s+(only\s+)?{_NAME}(\s+(as\s+)?\"?\w+\"?)?\s+set\b"
    rf"|\binsert\s+into\s+{_NAME}[\s(].*\bdo\s+update\b",
    re.IGNORECASE | re.DOTALL,
)
#: What a row of it is called where nothing in the file says so.
_ROWS = frozenset({"org", "organization", "organisation"})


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


def _last(node: ast.AST) -> str:
    """The last name of `a.b.c`."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


class _File:
    """What the names of a file stand for, and which of its statements write the settings."""

    def __init__(self, tree: ast.Module) -> None:
        self.nodes = list(ast.walk(tree))
        self.bound: dict[str, list[ast.expr]] = {}
        for node in self.nodes:
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value:
                for target in [node.target] if not isinstance(node, ast.Assign) else node.targets:
                    if isinstance(target, ast.Name):
                        self.bound.setdefault(target.id, []).append(node.value)
        self.models = self._names_of("Organization")
        self.updates = self._names_of("update")
        self.inserts = self._names_of("insert")
        self.rows = _ROWS | {
            name for name, values in self.bound.items() if any(map(self._makes_a_row, values))
        }
        self.statements = {id(node) for node in self.nodes if self._changes_columns(node)}

    def _names_of(self, what: str) -> set[str]:
        names = {what} | {
            one.asname
            for node in self.nodes
            if isinstance(node, ast.ImportFrom)
            for one in node.names
            if one.name == what and one.asname
        }
        while more := {
            name
            for name, values in self.bound.items()
            if name not in names and any(self._stands_for(value, names) for value in values)
        }:
            names |= more
        return names

    def _stands_for(self, node: ast.expr, names: set[str]) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "__table__":
            node = node.value
        if isinstance(node, ast.Call) and _last(node.func) in ("aliased", "cast") and node.args:
            return self._stands_for(node.args[-1 if _last(node.func) == "cast" else 0], names)
        return _last(node) in names

    def _is_model(self, node: ast.expr) -> bool:
        return self._stands_for(node, self.models)

    def _makes_a_row(self, node: ast.expr) -> bool:
        """`Organization(...)`, or one got by its id."""
        node = node.value if isinstance(node, ast.Await) else node
        return isinstance(node, ast.Call) and (
            self._is_model(node.func)
            or (_last(node.func) in ("get", "get_one") and any(map(self._is_model, node.args)))
        )

    def _changes_columns(self, node: ast.AST) -> bool:
        """An update or an upsert of an organisation that is not seen to leave the settings
        alone."""
        if not isinstance(node, ast.Call):
            return False
        if _last(node.func) == "on_conflict_do_update":
            start = node.func
            while isinstance(start, ast.Attribute | ast.Call):
                if isinstance(start, ast.Call) and self._starts(start, self.inserts):
                    given = [one.value for one in node.keywords if one.arg == "set_"]
                    return not given or not all(map(self._spares, given))
                start = start.func if isinstance(start, ast.Call) else start.value
            return False
        if not self._starts(node, self.updates):
            return False
        given = [
            call
            for call in self.nodes
            if isinstance(call, ast.Call) and _last(call.func) == "values" and self._on(call, node)
        ]
        return not given or not all(
            all(map(self._spares, call.args))
            and all(
                one.arg != "settings" and (one.arg is not None or self._spares(one.value))
                for one in call.keywords
            )
            for call in given
        )

    def _starts(self, node: ast.Call, names: set[str]) -> bool:
        """`update(Organization)` or `Organization.__table__.update()`."""
        if _last(node.func) not in names:
            return False
        return any(map(self._is_model, node.args)) or (
            isinstance(node.func, ast.Attribute) and self._is_model(node.func.value)
        )

    @staticmethod
    def _on(call: ast.Call, start: ast.Call) -> bool:
        node: ast.AST = call
        while node is not start and isinstance(node, ast.Attribute | ast.Call):
            node = node.func if isinstance(node, ast.Call) else node.value
        return node is start

    def _spares(self, given: ast.expr) -> bool:
        """Whether these are plainly other columns."""
        return isinstance(given, ast.Dict) and all(
            key is not None and self._is_another(key) for key in given.keys
        )

    def _is_another(self, key: ast.expr) -> bool:
        if isinstance(key, ast.Constant):
            return key.value != "settings"
        if isinstance(key, ast.IfExp):
            return self._is_another(key.body) and self._is_another(key.orelse)
        if isinstance(key, ast.Name):
            values = self.bound.get(key.id, [])
            return bool(values) and all(
                not isinstance(one, ast.Name) and self._is_another(one) for one in values
            )
        return isinstance(key, ast.Attribute) and key.attr != "settings"

    def writes(self, node: ast.AST) -> bool:
        if id(node) in self.statements or _writes(node):
            return True
        if not isinstance(node, ast.Call) or not node.args:
            return False
        first, called = node.args[0], _last(node.func)
        if called == "merge":
            return self._makes_a_row(first) or _last(first) in self.rows
        return (
            called == "setattr"
            and not isinstance(node.args[1], ast.Constant)
            and (_last(first) in self.rows or self._makes_a_row(first))
        )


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
    return called in ("setattr", "flag_modified") and any(
        isinstance(one, ast.Constant) and one.value == "settings" for one in node.args
    )


def _writers(root: Path) -> set[str]:
    found: set[str] = set()
    for path in root.rglob("*.py"):
        name = path.relative_to(root).as_posix()
        file = _File(ast.parse(path.read_text(encoding="utf-8")))
        found |= {
            f"{name}:{getattr(node, 'lineno', 0)}"
            for node in file.nodes
            if file.writes(node)
            and [ast.unparse(one) for one in _targets(node)] != [_NOT_THEIRS.get(name)]
        }
    return found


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
        "org = m.Organization; update(org).values(settings={})",
        "org = m.Organization; update(org).values({org.settings: {}})",
        "org = m.Organization; column = org.settings; update(org).values({column: {}})",
        "org = aliased(m.Organization); update(org).values({'settings': {}})",
        "m.Organization.__table__.update().values(settings={})",
        "table = m.Organization.__table__; table.update().values(**{'settings': {}})",
        "from sqlalchemy import update as change; change(m.Organization).values(settings={})",
        "from oc8.models import Organization as O; update(O).values(settings={})",
        "change = sa.update; change(m.Organization).values(settings={})",
        "update(m.Organization).where(m.Organization.id == t).values(changed)",
        "update(m.Organization).values(**changed)",
        "insert(m.Organization).values(row).on_conflict_do_update(set_={'settings': {}})",
        "org = m.Organization; insert(org).values(row).on_conflict_do_update(set_=row)",
        "await db.merge(m.Organization(id=t, settings={}))",
        "await db.execute(update(m.Organization), [{'id': t, 'settings': {}}])",
        "row = m.Organization(id=t); await db.merge(row)",
        "setattr(org, key, {})",
        "row = await db.get(m.Organization, t); setattr(row, key, {})",
        "text(\"UPDATE public.organization SET settings = '{}'\")",
        "text(\"UPDATE organization o SET settings = '{}'\")",
        'text(\'UPDATE ONLY "public"."organization" AS o SET settings = 1\')',
        "text('INSERT INTO organization (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET a = 1')",
    ],
)
def test_the_check_sees_a_stray_write(tmp_path: Path, line: str) -> None:
    (tmp_path / "stray.py").write_text(f"async def f():\n    {line}\n")
    assert _writers(tmp_path) == {"stray.py:2"}


def test_the_check_lets_other_columns_of_an_organisation_be(tmp_path: Path) -> None:
    """As `notifications.events` notes the day it reminded the administrators."""
    (tmp_path / "days.py").write_text(
        "org = m.Organization\ncolumn = org.reminded_at if remind else org.told_at\n"
        "update(org).where(org.id == t).values({column: now}).returning(org.id)\n"
        "update(org).where(org.id == t).values(told_at=now)\n"
        "insert(m.Organization).values(id=t, settings={})\nsetattr(agent, key, {})\n"
        "insert(org).values(id=t).on_conflict_do_update(set_={'told_at': now})\n"
    )
    assert _writers(tmp_path) == set()


def test_the_check_lets_reading_be(tmp_path: Path) -> None:
    (tmp_path / "reads.py").write_text(
        "a = org.settings['a']\nb = org.settings.get('b')\nsettings = dict(org.settings)\n"
        "settings['a'] = 1\nq = select(m.Organization.settings)\n"
        "update(m.Agent).values(settings=1)\n"
    )
    assert _writers(tmp_path) == set()
