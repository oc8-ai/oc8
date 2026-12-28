"""Wherever entries travel, who read them travels too (R135): a release of one
agent must not open what another, or nobody knows who, read."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest

import oc8
from oc8 import models as m
from oc8.data_rights.results import content_audience, flow_hidden, hidden_among
from oc8.data_rights.touched import (
    COLLEAGUES,
    FLOW_AREAS_KEY,
    OUTSIDE_WORDS,
    PRIVATE_WORDS,
    Mark,
    inherit_from_files,
    mark_of,
    read_by,
    readers_of,
    runs_mark,
    take_over,
    with_colleagues_words,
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


def test_what_is_of_no_system_has_no_reader() -> None:
    """No release is about it, so there is none a reader could open it by."""
    of_none = {OUTSIDE_WORDS, PRIVATE_WORDS, COLLEAGUES}
    assert read_by(NORA, of_none) == read_by(None, of_none) == frozenset()
    assert readers_of({"data_areas": sorted(of_none)}) == frozenset()


@pytest.mark.parametrize("said", [HERS, NOBODYS, frozenset()])
def test_a_flow_told_a_colleagues_words_forgets_no_reader(said: frozenset[str]) -> None:
    told = with_colleagues_words({"data_areas": [ENTRY], "data_areas_read_by": sorted(said)})
    assert mark_of(told).entries == {ENTRY, COLLEAGUES}
    assert mark_of(told).readers == (said or NOBODYS)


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


@pytest.mark.asyncio
@pytest.mark.usefixtures("shipped_capas", "redis_url")
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("read", ["herself", "by another", "by nobody knows whom"])
async def test_a_colleagues_words_open_nothing_beside_them(
    office: Office, read: str, named: bool
) -> None:
    """Ben may ask Nora for all of the system: for what she read, whether or not somebody
    is `named` the reader of what the run was told of colleagues."""
    entry, bob = office.accounting, await office.new_agent(office.team)
    await office.world.release_agent(office.agent, "odoo", {"all"}, office.team)
    readers = {
        "herself": read_by(office.agent.id, [entry]),
        "by another": read_by(bob.id, [entry]),
        "by nobody knows whom": frozenset[str](),
    }[read]
    run_id = await office.left(entry, data_areas_read_by=sorted(readers))
    of_them = {f"{office.agent.id} {COLLEAGUES}"} if named else set[str]()
    async with office.world.app_session(office.world.tenant) as db:
        before = await content_audience(db, run_id)
        run = await db.get_one(m.AgentRun, run_id)
        await take_over(db, run, {COLLEAGUES}, readers=of_them)
        await db.flush()
        assert run.context["data_areas"] == sorted([entry, COLLEAGUES])
        assert readers_of(run.context) - of_them == (readers or read_by(None, [entry]))
        hidden = await hidden_among(db, [run_id], member_id=office.ben)
        assert (run_id not in hidden) is (read == "herself")
        assert await content_audience(db, run_id) == before
        flow = m.FlowRun(
            tenant_id=office.world.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: (await runs_mark(db, [run_id])).stored()},
        )
        db.add(flow)
        await db.flush()
        assert await flow_hidden(db, flow, member_id=office.ben) is (read != "herself")


def _name(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {"data_areas": "AREAS_KEY", "data_areas_read_by": "READ_BY_KEY"}.get(node.value, "")
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


#: Of no system (`touched.of_a_release`): `read_by` names no reader of them, and none could
#: open them, as no release is about them. So there is nothing to say.
_WITHOUT_READER = {"OUTSIDE_WORDS", "COLLEAGUES"}


def _have_no_reader(entries: ast.AST | None) -> bool:
    """Whether the code itself shows that there is nothing but such entries: it lists them
    by name, or keeps only them of others."""
    match entries:
        case ast.Call(func=ast.Name(id="frozenset"), args=[listed], keywords=[]):
            return _have_no_reader(listed)
        case ast.BinOp(op=ast.BitAnd(), right=ast.Set() as kept):
            return _have_no_reader(kept)
        case ast.Set(elts=listed):
            return all(_name(one) in _WITHOUT_READER for one in listed)
    return False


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
            named = {keyword.arg: keyword.value for keyword in node.keywords}
            called = _name(node.func)
            if called in ("take_over", "append_data_areas") and "readers" not in named:
                if not _have_no_reader(node.args[2] if len(node.args) > 2 else None):
                    found.append((node.lineno, called))
            entries = node.args[0] if node.args else named.get("entries")
            if called == "Mark" and entries is not None and "readers" not in named:
                if not _have_no_reader(entries) and len(node.args) < 4:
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
        "Mark(entries=e)",
        "Mark(frozenset({COLLEAGUES, e}))",
        "Mark(frozenset({OUTSIDE_WORDS, e}))",
        "Mark(frozenset({COLLEAGUES}) | e)",
        "Mark(frozenset({COLLEAGUES, *e}))",
        "Mark(frozenset({PRIVATE_WORDS}))",
        "Mark(e - {COLLEAGUES})",
        "await take_over(db, run, {COLLEAGUES, e})",
        "await take_over(db, run, {COLLEAGUES} | e)",
        "await take_over(db, run, e | {COLLEAGUES})",
        "await take_over(db, run, e & {COLLEAGUES, f})",
    ],
)
def test_the_sweep_finds_it(code: str) -> None:
    assert _writes(ast.parse(f"async def f():\n    {code}"))


@pytest.mark.parametrize(
    "code",
    [
        "Mark(frozenset({OUTSIDE_WORDS}))",
        "Mark(frozenset({COLLEAGUES}))",
        "Mark(entries=frozenset({COLLEAGUES}))",
        "Mark(entries=e, readers=f)",
        "await take_over(db, run, {COLLEAGUES})",
        "await take_over(db, run, e & {COLLEAGUES})",
    ],
)
def test_it_lets_pass_what_has_no_reader(code: str) -> None:
    assert not _writes(ast.parse(f"async def f():\n    {code}"))
