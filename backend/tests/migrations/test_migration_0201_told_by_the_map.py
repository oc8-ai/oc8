"""Migration 0201: what agents kept of colleagues' words before runs were marked for them."""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from oc8 import models as m
from oc8.data_rights.touched import COLLEAGUES, flow_mark, handed_to, with_colleagues_words
from oc8.world.given import GIVEN_KEY

_ROOT = Path(__file__).resolve().parents[2]
_AREA = "odoo_mcp/primary:contacts"
_READ = f"{uuid.UUID(int=7)} {_AREA}"
_MARKS = {
    "agent_run": "data_mark",
    "memory_record": "metadata",
    "file_attachment": "data_rights",
    "data_board_batch": "data_rights",
    "flow_run": "context->'__data_areas'",
}

_RUN: dict[str, Any] = {"state": "done", "cursor": {}, "messages": "[]"}


def _module() -> Any:
    path = _ROOT / "migrations" / "versions" / "0201_world_watch.py"
    spec = importlib.util.spec_from_file_location("oc8_migration_0201", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Kept:
    """Runs of one organisation and what they kept."""

    def __init__(self, conn: sa.Connection) -> None:
        self.conn, self.tenant = conn, uuid.uuid4()
        self.now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)

    def _add(self, table: str, **values: Any) -> uuid.UUID:
        id_ = values.setdefault("id", uuid.uuid4())
        values = {"tenant_id": self.tenant, **values}
        given = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in values.items()}
        names = ", ".join(f":{k}" for k in given)
        # Whose rows these are is not the question here.
        self.conn.execute(sa.text("SET session_replication_role = replica"))
        self.conn.execute(
            sa.text(f"INSERT INTO {table} ({', '.join(given)}) VALUES ({names})"), given
        )
        self.conn.execute(sa.text("SET session_replication_role = origin"))
        return id_

    def run(
        self,
        *,
        source: str = "chat",
        read: str | None = None,
        task: uuid.UUID | None = None,
        key: str | None = None,
        **context: Any,
    ) -> uuid.UUID:
        """Each a minute after the one before. `read`: what the audit has of it."""
        self.now += dt.timedelta(minutes=1)
        context = {k: str(v) if isinstance(v, uuid.UUID) else v for k, v in context.items()}
        mark = context if "data_areas" in context else {}
        values = {"source": source, "context": context, "data_mark": mark}
        values |= {"created_at": self.now, "task_id": task, "idempotency_key": key}
        id_ = self._add("agent_run", agent_id=uuid.uuid4(), **_RUN, **values)
        if read is not None:
            self.audit({"run_id": str(id_)}, read)
        return id_

    def audit(self, resource: Any, action: str = "world.read") -> None:
        self._add(
            "audit_event",
            actor_type="agent",
            category="tool_action",
            action=action,
            resource=json.dumps(resource),
            prev_hash=b"",
            hash=b"",
        )

    def put(self, table: str, column: str, id_: uuid.UUID, value: Any, raw: bool = False) -> None:
        """`value` there in place of all that was, as another version or a restore left it."""
        put = sa.text(f"UPDATE {table} SET {column} = CAST(:value AS jsonb) WHERE id = :id")
        self.conn.execute(put, {"id": id_, "value": value if raw else json.dumps(value)})

    def shape(self, id_: uuid.UUID) -> str:
        """What a failed test says of a row."""
        return " ".join(
            f"{table}: {found}"
            for table, column in {**_MARKS, "agent_run": "context", "flow_run": "context"}.items()
            for found in self.conn.execute(
                sa.text(f"SELECT left({column}::text, 200) FROM {table} WHERE id = :id"),
                {"id": id_},
            ).scalars()
        )

    def clear(self) -> None:
        self.conn.execute(sa.text("SET session_replication_role = replica"))
        for table in (
            *_MARKS,
            "audit_event",
            "approval_request",
            "handoff",
            "agent_batch",
            "chat_message",
            "chat_session",
            "run_outcome",
        ):
            gone = sa.text(f"DELETE FROM {table} WHERE tenant_id = :t")
            self.conn.execute(gone, {"t": self.tenant})
        self.conn.execute(sa.text("SET session_replication_role = origin"))

    def memory(self, run: uuid.UUID | None, **metadata: Any) -> uuid.UUID:
        values = {"content": "a", "status": "approved", "metadata": metadata, "source_run_id": run}
        return self._add("memory_record", store_id=uuid.uuid4(), written_by=uuid.uuid4(), **values)

    def outcome(
        self,
        run: uuid.UUID,
        lesson: uuid.UUID,
        kind: str = "feedback_down",
        detail: Any = None,
        by: uuid.UUID | None = None,
    ) -> None:
        said = {"kind": kind, "detail": detail, "verdict": "bad", "agent_id": uuid.uuid4()}
        said["actor_member_id"] = by
        self._add("run_outcome", run_id=run, lesson_record_id=lesson, **said)

    def file(self, run: uuid.UUID, mark: Any = None, owner: str = "agent_run") -> uuid.UUID:
        values = {"bucket_key": str(uuid.uuid4()), "filename": "a", "content_type": "a"}
        of = {
            "owner_type": owner,
            "owner_id": run,
            "size_bytes": 1,
            "is_image": False,
            "data_rights": mark,
        }
        return self._add("file_attachment", **of, **values)

    def card(self, **values: Any) -> uuid.UUID:
        self.now += dt.timedelta(minutes=1)
        texts = {
            "agent_id": uuid.uuid4(),
            "action_type": "a",
            "status": "rejected",
            "title": "a",
            "detail": "",
        }
        return self._add(
            "approval_request", **texts, **{"payload": {}, "decided_at": self.now, **values}
        )

    def flow(
        self, key: str | None = None, id: uuid.UUID | None = None, **context: Any
    ) -> uuid.UUID:
        return self._add(
            "flow_run",
            flow_version_id=uuid.uuid4(),
            status="running",
            current_stages="[]",
            context=context,
            trigger_key=key,
            **({"id": id} if id is not None else {}),
        )

    def batch(self, flow: uuid.UUID | None) -> uuid.UUID:
        of = {"agent_id": uuid.uuid4(), "created_by": uuid.uuid4(), "name": "a", "columns": "[]"}
        return self._add("agent_batch", flow_run_id=flow, token_cap=1, **of)

    def chat(self, member: uuid.UUID) -> uuid.UUID:
        return self._add("chat_session", member_id=member, agent_id=uuid.uuid4(), title="a")

    def message(self, chat: uuid.UUID, by: uuid.UUID | None) -> uuid.UUID:
        return self._add("chat_message", session_id=chat, role="user", author_member_id=by)

    def handoff(self, source: uuid.UUID | None, target: uuid.UUID, flow: Any = None) -> None:
        ids = ("handoff_type_id", "source_department_id", "target_department_id", "created_by")
        self._add(
            "handoff",
            source_task_id=source,
            target_task_id=target,
            flow_run_id=flow,
            payload={},
            attachments="[]",
            status="completed",
            gate="auto",
            **{name: uuid.uuid4() for name in ids},
        )

    def board_rows(self, run: uuid.UUID) -> uuid.UUID:
        of = {"board_id": uuid.uuid4(), "dataset": "a", "as_of": self.now, "row_count": 1}
        return self._add("data_board_batch", run_id=run, **of)

    def says(self, table: str, id_: uuid.UUID) -> Any:
        column = "context" if table == "agent_run" else _MARKS[table]
        query = f"SELECT {column} FROM {table} WHERE id = :id"
        return self.conn.execute(sa.text(query), {"id": id_}).scalar_one()

    def marked(self) -> set[uuid.UUID]:
        """Everything of the organisation that says it is of colleagues."""
        found: set[uuid.UUID] = set()
        values = {"t": self.tenant, "mark": json.dumps({"data_areas": [COLLEAGUES]})}
        for table, column in _MARKS.items():
            query = f"SELECT id FROM {table} WHERE tenant_id = :t AND {column} @> :mark"
            found |= set(self.conn.execute(sa.text(query), values).scalars())
        return found

    def versions(self) -> list[Any]:
        """Another one after any write."""
        return [
            self.conn.execute(
                sa.text(f"SELECT id, xmin FROM {table} WHERE tenant_id = :t ORDER BY id"),
                {"t": self.tenant},
            ).all()
            for table in _MARKS
        ]


@pytest.fixture
def kept(pg_url: str) -> Iterator[Kept]:
    """Its rows are there for every connection, until the test is over."""
    engine = sa.create_engine(pg_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        one = Kept(conn)
        yield one
        one.clear()
    engine.dispose()


def _mark(one: Kept, **patched: Any) -> None:
    module = _module()
    for name, value in patched.items():
        setattr(module, name, value)
    with Operations.context(MigrationContext.configure(one.conn)):
        module._mark_told_by_the_map()


def test_what_runs_kept_that_the_map_told_something_is_marked(kept: Kept) -> None:
    held = {"data_areas": [_AREA], "data_areas_read_by": [_READ], "data_areas_unasked": True}
    looked = kept.run(read="world.read")
    also = kept.run(read="world.read", said="x", **held)
    given = kept.run(source="manual", **{GIVEN_KEY: "given"})
    first, second = kept.memory(looked), kept.memory(also, member_id="b", **held)
    # A memory put in other words is another record, of the run that did it.
    better = kept.memory(kept.run(), previous_record_id=str(first))
    best = kept.memory(None, previous_record_id=str(better))
    # And a lesson may name the run only here.
    refined, lesson = kept.memory(None, refined_by_run_id=str(looked)), kept.memory(None)
    kept.outcome(looked, lesson)
    bare, file = kept.file(given), kept.file(also, held)

    rows = kept.board_rows(looked)

    # What never read the map, or was told nothing by it.
    for run in (
        kept.run(),
        kept.run(read="tool.call:search_records", **held),
        kept.run(source="manual", **{GIVEN_KEY: "nothing"}),
        kept.run(source="manual", **{GIVEN_KEY: "not_read"}),
    ):
        kept.memory(run)
        kept.file(run)
        kept.board_rows(run)
    kept.memory(None)
    kept.file(looked, owner="chat_message")

    _mark(kept)
    runs, memories = {looked, also, given}, {first, second, better, best, refined, lesson}
    assert kept.marked() == {*runs, *memories, bare, file, rows}
    # Beside what was there, as a run writes it.
    now = {**held, "data_areas": sorted([_AREA, COLLEAGUES])}
    assert kept.says("agent_run", also) == {"said": "x", **now}
    assert kept.says("memory_record", second) == {"member_id": "b", **now}
    assert kept.says("file_attachment", file) == now
    assert kept.says("file_attachment", bare) == {"data_areas": [COLLEAGUES]}

    before = kept.versions()
    _mark(kept)
    assert kept.versions() == before


def test_who_heard_it_from_such_a_run_is_marked_too(kept: Kept) -> None:
    """Along every link that is stored, however far."""
    chat, other_chat, tasks = uuid.uuid4(), uuid.uuid4(), [uuid.uuid4() for _ in range(3)]
    before = kept.run(chat_session_id=chat)
    lead = kept.run(chat_session_id=chat)
    child = kept.run(source="delegation", parent_run_id=lead)
    looked = kept.run(source="delegation", parent_run_id=child, read="world.read", task=tasks[0])
    wake = kept.run(source="delegation", wake_of_run_id=looked)
    later = kept.run(chat_session_id=chat)
    decided = kept.run(source="decision", decision_of_run_id=wake)
    pinned = kept.run(
        chat_session_id=other_chat,
        context_manifest=[{"kind": "run", "id": str(later)}],
    )
    after_it = kept.run(chat_session_id=other_chat)
    file = kept.file(decided)
    call = {"tool": "send", "arguments": {"deep": [{"file": str(file)}]}}
    named = kept.run(source="cron", toolCalls=[call])
    card = kept.card(payload={"run_id": str(named)})
    of_card = kept.run(context_manifest=[{"kind": "approval", "id": str(card)}])
    of_chat = kept.run(context_manifest=[{"kind": "chat_session", "id": str(chat)}])
    handed = kept.run(source="handoff", task=tasks[1])
    kept.handoff(tasks[0], tasks[1])
    marked = {lead, child, looked, wake, later, decided, pinned, after_it, named, of_card}
    marked |= {of_chat, handed, file, kept.memory(handed)}

    # Of the same task but nothing handed on, and a decision that says so of itself only
    # where the source is one.
    kept.run(source="handoff", task=tasks[2])
    kept.run(source="chat", decision_of_run_id=looked)
    kept.run(chat_session_id=uuid.uuid4())
    kept.memory(before)
    _mark(kept)
    assert kept.marked() == marked


@pytest.mark.parametrize("written", ["{}", "file:{}", " file:{} ", "{{{}}}", "urn:uuid:{}"])
@pytest.mark.parametrize("how", [str, lambda id_: str(id_).upper(), lambda id_: id_.hex])
def test_an_id_a_call_names_is_known_however_it_is_written(
    kept: Kept, written: str, how: Any
) -> None:
    """As the tools read it (`uuid.UUID`, `oc8.agent.run_files`)."""
    looked = kept.run(read="world.read")
    file = kept.file(looked)
    calls = [{"arguments": {"files": [written.format(how(file))]}}]
    told = kept.run(source="cron", toolCalls=calls)
    kept.run(source="cron", toolCalls=[{"arguments": {"text": f"Not an id: {file} is a file"}}])
    _mark(kept)
    assert kept.marked() == {looked, file, told}


def test_nor_does_it_leave_a_flow_or_a_conversation_out(kept: Kept) -> None:
    flow = kept.flow()
    early = kept.run(source="flow", __flow_run_root=flow)
    looked = kept.run(source="flow", __flow_run_root=flow, read="world.read")
    # The next stage, a later round, an item, and what they hand on.
    later = [kept.run(source=source, __flow_run_root=flow) for source in ("flow", "batch")]
    task = uuid.uuid4()
    kept.handoff(None, task, flow)
    handed = kept.run(source="handoff", task=task)
    # What the end of one started, all of it.
    after = kept.flow(key=f"flow_run:{flow}:{uuid.uuid4()}")
    last = kept.run(source="flow", __flow_run_root=after)
    by_run = kept.flow(key=f"agent_run:{handed}:{uuid.uuid4()}")
    of_it = kept.run(source="flow", __flow_run_root=by_run)

    talk = {"source": "whatsapp", "login_id": str(uuid.uuid4()), "key": "+49"}
    kept.run(source="event", conversation=talk)
    said = kept.run(source="event", conversation=talk, read="world.read")
    again = kept.run(source="event", conversation=dict(reversed(talk.items())))
    kept.run(source="event", conversation={**talk, "key": "+43"})
    _mark(kept)
    flows = {flow, after, by_run}
    assert kept.marked() == {*flows, looked, *later, handed, last, of_it, said, again}
    assert early not in kept.marked()


def test_a_flow_knows_its_runs_from_before_they_named_it(kept: Kept) -> None:
    """Its stages by what it keeps of them, its items by their keys, every try of one."""
    first, looked, last = kept.run(source="flow"), kept.run(read="world.read"), kept.run()
    ids = [{"run_id": str(run)} for run in (first, looked, last)]
    flow = kept.flow(first=ids[0], __history={"a": [ids[1]]}, last=ids[2])
    items = kept.batch(flow)
    tries = [kept.run(source="batch", key=f"batch:{items}:{uuid.uuid4()}:{n}") for n in (1, 2)]
    kept.run(source="batch", key=f"batch:{kept.batch(None)}:{uuid.uuid4()}:1")

    other = kept.flow()
    key = f"batch:{kept.batch(other)}:{uuid.uuid4()}:1"
    read = kept.run(source="batch", key=key, read="world.read")
    _mark(kept)
    assert kept.marked() == {looked, last, flow, *tries, read, other}


def test_who_was_told_why_somebody_decided_so_is_marked(kept: Kept) -> None:
    def held(**call: Any) -> uuid.UUID:
        return kept.run(resolved_tool_approvals=[{"decision": "reject", "reason": "", **call}])

    told = [held(reason="too dear"), held(edited_to={"body": "b"})]
    held()
    held(decision="approve", reason="fine")
    for reason in ("only the open ones", None, "  "):
        card = kept.card(reason=reason)
        run = kept.run(source="decision", key=f"decision:{card}")
        told += [run] if reason == "only the open ones" else []

    flow_id = uuid.uuid4()
    first = kept.run(source="flow", __flow_run_root=flow_id)
    card = kept.card(reason="Not this one")
    second = kept.run(source="flow", __flow_run_root=flow_id)
    entry = {"approval_id": str(card), "reason": "Not this one", "reason_source": "approval"}
    kept.flow(id=flow_id, __history={"ok": [entry]})
    failed_id = uuid.uuid4()
    kept.run(source="flow", __flow_run_root=failed_id)
    kept.flow(
        id=failed_id, __history={"ok": [{**entry, "approval_id": None, "reason_source": "error"}]}
    )
    _mark(kept)
    assert kept.marked() == {*told, second, flow_id}
    assert first not in kept.marked()


def test_a_lesson_of_a_colleagues_words_is_marked(kept: Kept) -> None:
    """Though its run heard none."""
    run = kept.run()
    rated, refused = kept.memory(run), kept.memory(run)
    kept.outcome(run, rated, detail="The sums first")
    kept.outcome(run, refused, "approval_rejected", "Not this one")
    better = kept.memory(kept.run(), previous_record_id=str(rated))
    for kind, detail in (
        ("feedback_down", None),
        ("feedback_down", " "),
        ("run_failed", "No"),
    ):
        kept.outcome(run, kept.memory(run), kind, detail)
    _mark(kept)
    assert kept.marked() == {rated, refused, better}


def test_a_correction_in_a_chat_is_marked_if_somebody_else_wrote_it(kept: Kept) -> None:
    owner, other = uuid.uuid4(), uuid.uuid4()
    chat = kept.chat(owner)
    marked = set()
    for author, by, strange in (
        (None, owner, False),
        (owner, None, False),
        (owner, other, True),
        (other, other, False),
        (other, owner, True),
    ):
        run = kept.run(chat_session_id=chat, reply_to_message_id=kept.message(chat, author))
        lesson = kept.memory(run)
        kept.outcome(run, lesson, "chat_correction", "No, net", by)
        marked |= {lesson} if strange else set()
    # Work started from the chat says for whom.
    run = kept.run(chat_session_id=chat, for_member=other)
    kept.outcome(run, kept.memory(run), "chat_correction", "No, net", other)
    # Nobody can tell any more whose turn it was.
    no_chat = kept.run(chat_session_id=uuid.uuid4())
    for by in (owner, None):
        for run in (uuid.uuid4(), no_chat):
            lesson = kept.memory(None)
            kept.outcome(run, lesson, "chat_correction", "No, net", by)
            marked.add(lesson)
    _mark(kept)
    assert kept.marked() == marked


def test_a_flow_that_goes_on_tells_its_next_round(kept: Kept, pg_url: str) -> None:
    """All that is there of the round is a handoff nobody has taken yet."""
    entry = {"approval_id": None, "reason": "Not this one", "reason_source": "approval"}
    known = {"data_areas": [_AREA], "data_areas_read_by": [_READ], "data_areas_unasked": True}
    before: list[Any] = [None, known, {**known, "says_private_words": True}]
    flows = [
        kept.flow(__history={"ok": [entry]}, kept="x", **({"__data_areas": b} if b else {}))
        for b in before
    ]
    kept.flow(__history={"ok": [{**entry, "reason": ""}]})
    tasks = [uuid.uuid4() for _ in flows]
    for flow, task in zip(flows, tasks, strict=True):
        kept.handoff(None, task, flow)
    _mark(kept)
    assert kept.marked() == set(flows)
    # As the engine writes it, but for an empty list of agents.
    for flow, was in zip(flows, before, strict=True):
        now = {key: value for key, value in with_colleagues_words(was).items() if value != []}
        assert kept.says("flow_run", flow) == now
    versions = kept.versions()
    _mark(kept)
    assert kept.versions() == versions

    # Taken after the upgrade.
    runs = [kept.run(source="handoff", task=task) for task in tasks]

    async def told(run_id: uuid.UUID) -> bool:
        engine = create_async_engine(pg_url)
        async with AsyncSession(engine) as db:
            _runs, (flow_id,) = await handed_to(db, await db.get_one(m.AgentRun, run_id))
            mark = await flow_mark(db, await db.get_one(m.FlowRun, flow_id))
        await engine.dispose()
        return COLLEAGUES in mark.entries

    assert [asyncio.run(told(run)) for run in runs] == [True] * 3


def test_a_flow_somebody_holds_makes_it_fail_too(kept: Kept, pg_url: str) -> None:
    held = kept.flow()
    run = kept.run(source="flow", read="world.read", __flow_run_root=held)
    engine = sa.create_engine(pg_url)
    with engine.connect() as other:
        other.execute(sa.text("SELECT 1 FROM flow_run WHERE id = :id FOR UPDATE"), {"id": held})
        with pytest.raises(RuntimeError, match=f"flow_run {held}.*again"):
            _mark(kept, _PATIENCE=0.0)
        other.rollback()
    engine.dispose()
    assert kept.marked() == {run}
    _mark(kept)
    assert kept.marked() == {run, held}


def test_a_link_leads_to_no_other_organisation(kept: Kept) -> None:
    """A model may name any id in a call."""
    ours, chat = kept.tenant, uuid.uuid4()
    looked = kept.run(read="world.read", chat_session_id=chat)
    file, flow = kept.file(looked), kept.flow()
    kept.tenant = uuid.uuid4()
    calls = [{"arguments": {"run_id": str(looked), "file": str(file)}}]
    theirs = kept.run(parent_run_id=looked, chat_session_id=chat, toolCalls=calls)
    reads = kept.run(read="world.read", __flow_run_root=flow)
    try:
        _mark(kept)
        assert kept.marked() == {reads}
    finally:
        gone = {"ids": [theirs, reads]}
        kept.conn.execute(sa.text("DELETE FROM agent_run WHERE id = ANY(:ids)"), gone)
        kept.tenant = ours
    assert kept.marked() == {looked, file}


def test_rows_somebody_holds_make_it_fail_when_all_others_are_done(kept: Kept, pg_url: str) -> None:
    held, free = kept.run(read="world.read"), kept.run(read="world.read")
    note = kept.memory(held)
    engine = sa.create_engine(pg_url)
    with engine.connect() as other:
        other.execute(sa.text("SELECT 1 FROM agent_run WHERE id = :id FOR UPDATE"), {"id": held})
        with pytest.raises(RuntimeError, match=f"agent_run {held}.*again"):
            _mark(kept, _PATIENCE=0.0)
        other.rollback()
    engine.dispose()
    assert kept.marked() == {free, note}
    _mark(kept)
    assert kept.marked() == {held, free, note}


def test_the_upgrade_does_it_and_the_way_down_leaves_it(kept: Kept) -> None:
    run = kept.run(read="world.read")
    note, file = kept.memory(run), kept.file(run)
    cfg = Config(str(_ROOT / "alembic.ini"))
    for before in (set(), {run, note, file}):
        command.downgrade(cfg, "0200")
        try:
            assert kept.marked() == before
        finally:
            command.upgrade(cfg, "head")
        assert kept.marked() == {run, note, file}


# ------------------------------------------------- what nobody expects, of old or restored data

#: Values that are no id, and that say something. The last is no escape, only looks like one.
_NO_IDS: Final[list[Any]] = [5, True, {"a": 1}, ["b"], "no id", "\\u0000"]
_NOTHING: Final[list[Any]] = [None, ""]
#: More than `jsonb_path_query` follows down to the end, less than what can be stored.
_DEEP: Final = 13_000


def _spelled(id_: uuid.UUID) -> list[str]:
    """As the app reads one too (`ids.uuid_or_none`)."""
    return [str(id_).upper(), id_.hex, f"{{{id_}}}"]


def _odd_rows(kept: Kept) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """A row of each shape: those that get the mark, and those that do not."""
    told: set[uuid.UUID] = set()
    fine: set[uuid.UUID] = set()
    looked = kept.run(read="world.read")
    told.add(looked)
    links = ("parent_run_id", "wake_of_run_id", "chat_session_id", "__flow_run_root")
    # What a run goes on from, or was given, and nobody can tell what that was.
    told |= {kept.run(**{key: odd}) for key in links for odd in _NO_IDS}
    told |= {kept.run(source="decision", decision_of_run_id=odd) for odd in _NO_IDS}
    told |= {kept.run(context_manifest=[{"kind": "run", "id": odd}]) for odd in _NO_IDS}
    told |= {kept.run(context_manifest=[{"kind": "file", "id": odd}]) for odd in _NOTHING}
    told |= {
        kept.run(context_manifest=odd)
        for odd in (5, "x", {"a": 1}, [None], [5], ["x"], [[]], [{}], [{"kind": None}])
    }
    told |= {kept.run(context_manifest=[{"kind": "later", "id": str(uuid.uuid4())}])}
    told |= {
        kept.run(resolved_tool_approvals=odd)
        for odd in (5, "x", ["x"], *([{"decision": "reject", "reason": r}] for r in (5, {"a": 1})))
    }
    # A link as somebody else would spell it, and in a call whose arguments are a text.
    told |= {kept.run(source="delegation", parent_run_id=one) for one in _spelled(looked)}
    told |= {
        kept.run(source="cron", toolCalls=calls)
        for calls in (
            [{"arguments": json.dumps({"run_id": str(looked)})}],
            json.dumps([{"arguments": {"run_id": str(looked)}}]),
            {"arguments": {"run_id": str(looked)}},
        )
    }
    talk = {"source": "whatsapp", "login_id": str(uuid.uuid4()), "key": 49}
    told.add(kept.run(source="event", read="world.read", conversation=talk))
    told.add(kept.run(source="event", conversation={**talk, "key": "49", "name": "Eva"}))

    # What says that there is nothing.
    fine |= {kept.run(**{key: none}) for key in links for none in _NOTHING}
    fine |= {
        kept.run(**{key: none})
        for key in ("context_manifest", "resolved_tool_approvals", "toolCalls", "conversation")
        for none in (None, [])
    }
    fine.add(kept.run(context_manifest=[{"kind": "agent", "id": None}]))
    fine |= {kept.run(source="cron", toolCalls=odd) for odd in (5, "x", [None, 5, "x", [], {}])}
    fine |= {kept.run(toolCalls=[{"arguments": odd}]) for odd in (*_NO_IDS, *_NOTHING)}
    fine |= {kept.run(conversation=odd) for odd in (*_NO_IDS, "")}
    fine |= {kept.run(source="event", conversation={"login_id": odd}) for odd in (None, 5, 5)}
    fine |= {kept.run(thing_given=odd) for odd in _NO_IDS}

    # An audit entry that names no run; and one of a run by another spelling.
    for odd in ({}, {"run_id": None}, *({"run_id": odd} for odd in _NO_IDS), ["run_id"], 5):
        kept.audit(odd)
    other = kept.run()
    kept.audit({"run_id": str(other).upper()})
    told.add(other)

    # Contexts and marks that are no objects.
    for whole in (None, 5, "x", [], ["x"], [{"a": 1}]):
        run = kept.run(read="world.read")
        kept.put("agent_run", "context", run, whole)
        told.add(run)
        fine.add(plain := kept.run())
        kept.put("agent_run", "context", plain, whole)
        for table, column, id_ in (
            ("memory_record", "metadata", kept.memory(looked)),
            ("file_attachment", "data_rights", kept.file(looked)),
            ("data_board_batch", "data_rights", kept.board_rows(looked)),
        ):
            kept.put(table, column, id_, whole)
            told.add(id_)
        fine.add(note := kept.memory(None))
        kept.put("memory_record", "metadata", note, whole)
        flow = kept.flow()
        told |= {flow, kept.run(source="flow", read="world.read", __flow_run_root=flow)}
        kept.put("flow_run", "context", flow, {"__data_areas": whole})
        flow = kept.flow()
        told |= {flow, kept.run(source="flow", read="world.read", __flow_run_root=flow)}
        kept.put("flow_run", "context", flow, whole)
    for areas in (None, 5, "x", {"a": 1}, [None, 5, {"a": 1}]):
        told.add(run := kept.run(read="world.read", data_areas=areas, data_areas_read_by=areas))
        told.add(kept.memory(run, data_areas=areas))

    # Rounds of a flow, its stages, what started it, and cards.
    for history in (5, "x", ["x"], {"a": "x"}, {"a": [5]}, [{"a": 1}]):
        told.add(kept.flow(__history=history))
    fine |= {kept.flow(__history=none) for none in (None, [], {}, {"a": None}, {"a": []})}
    for reason in (5, ["x"], {"a": 1}):
        entry = {"reason_source": "approval", "reason": reason, "approval_id": reason}
        told.add(kept.flow(__history={"a": [entry]}))
    fine |= {kept.flow(stage={"run_id": odd}) for odd in (*_NO_IDS, *_NOTHING)}
    told |= {kept.flow(key=key) for key in ("agent_run", "agent_run:", "flow_run:no id:x")}
    fine |= {kept.flow(key=key) for key in ("", ":", "x:y")}
    told.add(kept.flow(stage={"run_id": str(looked).upper()}))
    for payload in ({"run_id": odd} for odd in (*_NO_IDS, *_NOTHING)):
        card = kept.card(payload=payload)
        told.add(kept.run(context_manifest=[{"kind": "approval", "id": str(card)}]))

    # Deeper than anybody looks.
    deep = "[" * _DEEP + "]" * _DEEP
    told.add(run := kept.run())
    kept.put("agent_run", "context", run, f'{{"toolCalls": [{{"arguments": {deep}}}]}}', raw=True)
    told.add(flow := kept.flow())
    kept.put("flow_run", "context", flow, f'{{"a": {deep}}}', raw=True)
    return told, fine


def test_no_odd_row_stops_the_upgrade_or_is_passed_over(kept: Kept) -> None:
    """One failed it: a pin without an id. Where nobody can tell what a run was given, it gets
    the mark, as `private_work.pins_nobody_can_tell` has it."""
    cfg = Config(str(_ROOT / "alembic.ini"))
    command.downgrade(cfg, "0200")
    try:
        told, fine = _odd_rows(kept)
        command.upgrade(cfg, "head")
        marked = kept.marked()
        assert not told - marked, [kept.shape(id_) for id_ in told - marked]
        assert not marked & fine, [kept.shape(id_) for id_ in marked & fine]
        before = kept.versions()
        _mark(kept)
        assert kept.versions() == before
    finally:
        kept.clear()
        command.upgrade(cfg, "head")


def test_what_is_no_object_is_kept_beside_the_mark(kept: Kept) -> None:
    note, nothing = kept.memory(run := kept.run(read="world.read")), kept.memory(run)
    kept.put("memory_record", "metadata", note, ["x"])
    kept.put("memory_record", "metadata", nothing, None)
    _mark(kept)
    assert kept.says("memory_record", note) == {"was": ["x"], "data_areas": [COLLEAGUES]}
    assert kept.says("memory_record", nothing) == {"data_areas": [COLLEAGUES]}


def test_after_it_failed_half_way_it_can_go_either_way(kept: Kept) -> None:
    """Whatever stopped it, the database is as the version before knows it, but for marks."""
    run = kept.run(read="world.read")
    note = kept.memory(run)
    cfg = Config(str(_ROOT / "alembic.ini"))
    at = sa.text("SELECT version_num FROM alembic_version")
    command.downgrade(cfg, "0200")
    kept.conn.execute(
        sa.text(
            "CREATE FUNCTION no_more() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'no more'; END $$"
        )
    )
    kept.conn.execute(
        sa.text(
            "CREATE TRIGGER no_more BEFORE UPDATE ON memory_record "
            "FOR EACH ROW EXECUTE FUNCTION no_more()"
        )
    )
    try:
        for down_to in ("0200", "0189"):
            with pytest.raises(sa.exc.DBAPIError, match="no more"):
                command.upgrade(cfg, "head")
            assert kept.conn.execute(at).scalar_one() == "0200"
            assert kept.marked() == {run}
            left = sa.text("SELECT to_regclass('world_watch')")
            assert kept.conn.execute(left).scalar_one() is None
            command.downgrade(cfg, down_to)
            assert kept.conn.execute(at).scalar_one() == down_to
    finally:
        kept.conn.execute(sa.text("DROP FUNCTION no_more() CASCADE"))
        command.upgrade(cfg, "head")
    assert kept.marked() == {run, note}
