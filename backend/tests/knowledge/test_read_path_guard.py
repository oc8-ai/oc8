"""Forgetting the deleted_at predicate must fail the build, not the review.

`retrieval.py` is the only place that reads `kb_chunk` today, and both
production readers funnel through `retrieve_kb_context` -- but that is a fact
about the code as it stands, not a guarantee about the next read path somebody
adds. A read that forgets the predicate is indistinguishable from never having
deleted anything, and it fails silently: the deletion still LOOKS done
everywhere an operator would check.

So the rule is structural, in the idiom of
`tests/api/test_every_route_is_governed.py`: the model is referenced only inside
a named set of modules, and every read starts at `live_chunks()`.

The check is an IMPORT guard rather than a call-shape guard on purpose. Matching
`select(KbChunk)` would miss `db.get`, `select(KbChunk.content, ...)`, and the
raw SQL that hybrid retrieval will most naturally use.
"""

from __future__ import annotations

import ast
from pathlib import Path

from oc8.knowledge.chunks import live_chunks

SRC = Path(__file__).resolve().parents[2] / "src" / "oc8"

#: Every module allowed to name the model at all. Adding one here is a decision
#: about the read path, which is the point of making it a diff.
ALLOWED = {
    "models/__init__.py",
    "models/knowledge.py",
    "knowledge/chunks.py",
    "knowledge/ingest.py",
    "knowledge/tombstone.py",
    "knowledge/reconcile.py",
    # Projects (kb_id, source_uri) off `live_chunks()` to find what a narrowed
    # selection left out; every read there starts from the live predicate.
    "knowledge/scope_prune.py",
    "knowledge/retrieval.py",
}


def _references_the_model(path: Path) -> bool:
    """AST, not grep: `worker.py` explains the duplicate-KbChunk race it exists
    to prevent in a docstring, and a comment is not a read."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "KbChunk":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "KbChunk":
            return True
    return False


def test_kb_chunk_is_only_read_through_live_chunks() -> None:
    offenders = sorted(
        str(path.relative_to(SRC)) for path in SRC.rglob("*.py") if _references_the_model(path)
    )

    assert set(offenders) <= ALLOWED, (
        f"{sorted(set(offenders) - ALLOWED)} reads kb_chunk directly. Start from "
        "oc8.knowledge.chunks.live_chunks(), which carries the deleted_at "
        "predicate, or add the module to ALLOWED and say why in the diff."
    )
    assert "knowledge/chunks.py" in offenders, "live_chunks() is where the predicate lives"
    # And what it hands back actually carries the predicate, rather than being a
    # bare select() that every caller is trusted to narrow.
    assert "deleted_at IS NULL" in str(live_chunks())


#: The only modules allowed to read what a chunk SAYS (its text, embedding or
#: search vector) as opposed to writing or deleting rows. Both filter by what
#: the asking person may open at the source (`retrieval.source_access_condition`
#: and its callers); a new reader of chunk text has to be added here on purpose.
TEXT_READERS = {
    "models/knowledge.py",
    "knowledge/chunks.py",
    "knowledge/retrieval.py",
    # Finds the chunks still waiting for an embedding and embeds them; what it
    # reads goes to the embedding model, never back to a person.
    "knowledge/ingest.py",
}
_TEXT_COLUMNS = {"content", "embedding", "search_tsv"}


def _reads_chunk_text(path: Path) -> bool:
    """`KbChunk.content` / `.embedding` / `.search_tsv`, or raw SQL naming the
    table: either is a read of text that source access may hide."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _TEXT_COLUMNS
            and (
                (isinstance(node.value, ast.Name) and node.value.id == "KbChunk")
                or (isinstance(node.value, ast.Attribute) and node.value.attr == "KbChunk")
            )
        ):
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.lstrip().upper().startswith(("SELECT", "WITH"))
            and "kb_chunk" in node.value
        ):
            return True
    return False


def test_chunk_text_is_only_read_where_source_access_is_applied() -> None:
    offenders = sorted(
        str(path.relative_to(SRC)) for path in SRC.rglob("*.py") if _reads_chunk_text(path)
    )

    assert set(offenders) <= TEXT_READERS, (
        f"{sorted(set(offenders) - TEXT_READERS)} reads kb_chunk text. Chunks of a "
        "source that follows access are hidden per person: filter with "
        "oc8.knowledge.retrieval.source_access_condition, then add the module to "
        "TEXT_READERS and say why in the diff."
    )
    assert "knowledge/retrieval.py" in offenders, "the guard no longer sees the real reader"


def test_admin_chunk_routes_pass_the_caller_to_the_access_filter() -> None:
    """The handlers cannot reach `KbChunk`, so what stops one from skipping the
    filter is this: each calls its reader with the caller's access."""
    tree = ast.parse((SRC / "api" / "v1" / "knowledge.py").read_text())
    wanted = {
        "list_kb_documents": ("list_documents", "access"),
        "list_kb_chunks": ("list_chunks", "access"),
        "get_similar_chunks": ("similar_chunks", "viewer"),
    }
    handlers = {
        n.name: n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name in wanted
    }
    assert set(handlers) == set(wanted)
    for name, (reader, keyword) in wanted.items():
        calls = [
            c
            for c in ast.walk(handlers[name])
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == reader
        ]
        assert calls, f"{name} no longer calls {reader}"
        for c in calls:
            given = {k.arg: k.value for k in c.keywords}
            assert keyword in given, (
                f"{name} calls {reader} without `{keyword}=`: it would show chunks the caller "
                "may not open at the source"
            )
            value = given[keyword]
            assert not (isinstance(value, ast.Constant) and value.value is None), (
                f"{name} passes `{keyword}=None` to {reader}: that filters nothing"
            )


#: Every module that starts a read from `live_chunks()`. Each was checked:
#: `retrieval.py` applies the viewer's access filter; the others never hand
#: chunk text to a person (ingest embeds it, scope_prune and tombstone only
#: select ids and counts to prune or erase).
LIVE_CHUNKS_USERS = {
    "knowledge/chunks.py",
    "knowledge/retrieval.py",
    "knowledge/ingest.py",
    "knowledge/scope_prune.py",
    "knowledge/tombstone.py",
}


def _references_live_chunks(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Name) and node.id == "live_chunks":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "live_chunks":
            return True
        if isinstance(node, ast.alias) and node.name == "live_chunks":
            return True
    return False


def test_live_chunks_is_only_used_by_listed_modules() -> None:
    """`live_chunks()` is the one door to chunk rows, so a new module going
    through it is a new reader: it must be listed on purpose."""
    users = sorted(
        str(path.relative_to(SRC)) for path in SRC.rglob("*.py") if _references_live_chunks(path)
    )
    assert set(users) <= LIVE_CHUNKS_USERS, (
        f"{sorted(set(users) - LIVE_CHUNKS_USERS)} uses live_chunks(). If it returns chunk "
        "text to a person, filter with oc8.knowledge.retrieval.source_access_condition; then "
        "add the module to LIVE_CHUNKS_USERS and say why in the diff."
    )


#: Every caller of `retrieve_kb_context`, by module and function. A new one is
#: a new way for knowledge to reach an answer: it must be listed on purpose.
RETRIEVAL_CALLERS = {
    ("agent/preamble.py", "build_run_preamble"),
    ("agent/control_tools.py", "_execute_search_chat_files"),
    ("agent/control_tools.py", "execute_control_tool"),
}


def _is_viewer_for_run(value: ast.expr) -> bool:
    return (
        isinstance(value, ast.Await)
        and isinstance(value.value, ast.Call)
        and isinstance(value.value.func, ast.Name)
        and value.value.func.id == "viewer_for_run"
    )


def test_retrieval_answers_to_the_run_s_viewer() -> None:
    """The preamble, search_knowledge and search_chat_files filter by the
    person the answer goes back to: `viewer_for_run`, which gives a run that
    answers nobody live no person at all. Without `viewer=` retrieval sees
    what nobody sees; with the run's acting person (`resolve_acting_person`)
    a trigger acting for its creator would read their documents into a
    channel everybody reads."""
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(fn):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "retrieve_kb_context"
                ):
                    continue
                where = (path.relative_to(SRC).as_posix(), fn.name)
                found.add(where)
                given = {k.arg: k.value for k in call.keywords}
                assert "viewer" in given and _is_viewer_for_run(given["viewer"]), (
                    f"{where[0]}:{call.lineno} ({where[1]}) calls retrieve_kb_context "
                    "without `viewer=await viewer_for_run(...)`"
                )
    assert found == RETRIEVAL_CALLERS
