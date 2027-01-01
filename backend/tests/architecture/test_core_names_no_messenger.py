"""Core knows no messenger by name: what it says and does is the same for every channel, and
what one is called comes from its capa's manifest (`channels.registry.label_of`).

Looked at are the code and its texts. Comments and docstrings may name one as an example."""

from __future__ import annotations

import ast
import re
import tomllib
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Final

_ROOT: Final = Path(__file__).resolve().parents[3]
_CORE: Final = _ROOT / "backend" / "src" / "oc8"
_CAPAS: Final = _ROOT / "capas"

#: An ordinary word as well, for departments: it counts only as the whole of a text.
_ORDINARY: Final = frozenset({"teams"})

#: Where one is named today, and how often. THIS LIST MAY ONLY SHRINK: nothing is added to
#: it and no number goes up. Whoever takes a name out lowers the number here.
_TODAY: Final[dict[str, int]] = {
    # Oscar's mission names one as an example, and so do the five it had before, which are
    # kept word for word to know them again.
    "agent/assistant.py": 6,
    # What the right to set up channels says, in two languages.
    "authz/catalog.py": 2,
    # The name the door of every messenger had, as tools of editions may still say it.
    "copilot/door.py": 1,
    # The demo organisation has one capa of the kind.
    "seed/demo_showcase.py": 1,
}


def _names() -> frozenset[str]:
    """The names, labels and channel ids of the messengers that ship."""
    found: set[str] = set()
    for path in _CAPAS.glob("*/plugin.toml"):
        manifest = tomllib.loads(path.read_text(encoding="utf-8"))["plugin"]
        if manifest["type"] == "approval_channel":
            found |= {manifest["name"], manifest["name"].removesuffix("_approvals")}
            found.add(manifest["label"])
    return frozenset(name.casefold() for name in found)


def _docstrings(tree: ast.Module) -> set[int]:
    """The strings that only explain: every one that is a statement of its own."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }


def _texts(tree: ast.Module) -> Iterator[tuple[int, str]]:
    explains = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in explains:
                yield node.lineno, node.value


def _identifiers(tree: ast.Module) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node.lineno, node.id
        elif isinstance(node, ast.Attribute):
            yield node.lineno, node.attr
        elif isinstance(node, ast.arg | ast.keyword) and node.arg:
            yield node.lineno, node.arg
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node.lineno, node.name
        elif isinstance(node, ast.ImportFrom | ast.Import):
            module = getattr(node, "module", None)
            yield from ((node.lineno, one.name) for one in node.names)
            if module:
                yield node.lineno, module


def _named_in(source: str, names: frozenset[str]) -> list[int]:
    """The lines on which `source` names one."""
    inside = re.compile("|".join(sorted(map(re.escape, names - _ORDINARY))))
    tree = ast.parse(source)
    return sorted(
        [
            line
            for line, text in _texts(tree)
            if (said := text.casefold()) in names or inside.search(said)
        ]
        + [line for line, name in _identifiers(tree) if inside.search(name.casefold())]
    )


def test_the_shipped_messengers_are_found() -> None:
    assert {"telegram", "whatsapp", "teams", "microsoft teams"} <= _names()


def test_a_name_is_seen_in_code_and_texts_but_not_where_it_explains() -> None:
    names = frozenset({"zz_unknown", "teams"})
    assert _named_in('"""zz_unknown"""\n# zz_unknown\nteams = "Two teams"\n', names) == []
    for source in (
        'if channel == "Zz_Unknown": pass',
        'say("Write to zz_unknown.")',
        'say(f"{who} on zz_unknown")',
        "def to_zz_unknown(): pass",
        "import oc8.zz_unknown",
        'if channel == "teams": pass',
    ):
        assert _named_in(source, names), source


def test_core_names_no_messenger() -> None:
    names = _names()
    lines = {
        str(path.relative_to(_CORE)): found
        for path in sorted(_CORE.rglob("*.py"))
        if (found := _named_in(path.read_text(encoding="utf-8"), names))
    }
    counted = Counter({where: len(found) for where, found in lines.items()})
    more = {where: lines[where] for where in counted if counted[where] > _TODAY.get(where, 0)}
    assert not more, f"core names a messenger, use its capa's label instead: {more}"
    fewer = {where: counted[where] for where in _TODAY if counted[where] < _TODAY[where]}
    assert not fewer, f"named less often now, so lower the number in _TODAY: {fewer}"
