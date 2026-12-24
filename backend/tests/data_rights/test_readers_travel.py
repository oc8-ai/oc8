"""Wherever entries travel, who read them travels too (R135): a release of one
agent must not open what another, or nobody knows who, read."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest

import oc8
from oc8 import models as m
from oc8.data_rights.touched import (
    Mark,
    inherit_from_files,
    mark_of,
    read_by,
    readers_of,
    runs_mark,
    take_over,
)
from tests.data_rights.test_touched import Office, office

__all__ = ["office"]

ENTRY = "odoo/odoo:accounting"
NORA = uuid.uuid4()
HERS = read_by(NORA, [ENTRY])
NOBODYS = read_by(None, [ENTRY])


def test_an_entry_without_a_reader_was_read_by_nobody_known() -> None:
    assert readers_of({"data_areas": [ENTRY]}) == NOBODYS
    assert readers_of({"data_areas": [ENTRY], "data_areas_read_by": sorted(HERS)}) == HERS
    own = f"odoo/odoo:member:{NORA}"
    assert readers_of({"data_areas": [own, "oc8/outside:words"]}) == frozenset()


def test_together_with_a_known_one_it_stays_so() -> None:
    unknown = mark_of({"data_areas": [ENTRY]})
    assert (Mark(frozenset({ENTRY}), readers=HERS) | unknown).readers == HERS | NOBODYS


@pytest.mark.asyncio
@pytest.mark.usefixtures("shipped_capas", "redis_url")
async def test_of_runs_and_files_too(office: Office) -> None:
    entry = office.accounting
    hers, nobodys = read_by(office.agent.id, [entry]), read_by(None, [entry])
    told = await office.left(entry, data_areas_read_by=sorted(hers))
    silent = await office.left(entry)
    file_id = await office.file(told)
    into = await office.scheduled()
    async with office.world.app_session(office.world.tenant) as db:
        assert (await runs_mark(db, [told])).readers == hers
        assert (await runs_mark(db, [told, silent])).readers == hers | nobodys
        (await db.get_one(m.FileAttachment, file_id)).data_rights = {"data_areas": [entry]}
        run = await db.get_one(m.AgentRun, into)
        await inherit_from_files(db, run, [file_id])
        assert readers_of(run.context) == hers | nobodys
        # What the run already held without a reader is not lent the new one.
        old = await db.get_one(m.AgentRun, silent)
        await take_over(db, old, {entry}, readers=hers)
        assert readers_of(old.context) == hers | nobodys


def _name(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {"data_areas": "AREAS_KEY", "data_areas_read_by": "READ_BY_KEY"}.get(node.value, "")
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _writes(tree: ast.AST) -> list[tuple[int, str]]:
    """Where code hands entries on without saying who read them."""
    found = []
    for scope in ast.walk(tree):
        if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        stored = {
            _name(target.slice)
            for node in ast.walk(scope)
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Subscript)
        }
        for node in ast.walk(scope):
            if isinstance(node, ast.Dict):
                inner = {_name(key) for part in ast.walk(node) for key in getattr(part, "keys", [])}
                if "AREAS_KEY" in inner and "READ_BY_KEY" not in inner:
                    found.append((node.lineno, "a dict"))
            if not isinstance(node, ast.Call):
                continue
            named = {keyword.arg for keyword in node.keywords}
            called = _name(node.func)
            if called in ("take_over", "append_data_areas") and "readers" not in named:
                found.append((node.lineno, called))
            entries = node.args[0] if node.args else None
            words = {_name(part) for part in ast.walk(entries)} if entries is not None else set()
            if called == "Mark" and entries is not None and "readers" not in named:
                if "OUTSIDE_WORDS" not in words and len(node.args) < 4:
                    found.append((node.lineno, called))
        if "AREAS_KEY" in stored and "READ_BY_KEY" not in stored:
            found.append((scope.lineno, "a stored key"))
    return found


def test_no_code_writes_entries_without_their_readers() -> None:
    root = Path(oc8.__file__).parent
    found = [
        f"{path.relative_to(root)}:{line} {what}"
        for path in sorted(root.rglob("*.py"))
        for line, what in _writes(ast.parse(path.read_text()))
    ]
    assert found == []


@pytest.mark.parametrize(
    "code",
    [
        "x = {AREAS_KEY: 1}",
        "x = {'data_areas': 1}",
        "x[touched.AREAS_KEY] = 1",
        "await take_over(db, run, e)",
        "await append_data_areas(db, run, e, unasked=True)",
        "Mark(frozenset(e), unasked=True)",
    ],
)
def test_the_sweep_finds_it(code: str) -> None:
    assert _writes(ast.parse(f"async def f():\n    {code}"))
