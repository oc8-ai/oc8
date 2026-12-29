"""The session folder belongs to the container as much as to oc8: whatever oc8 opens in it
may have been put there by the agent. Only plain files of this session are read or written."""

from __future__ import annotations

import errno
import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from oc8.config import get_settings
from oc8.sandbox.types import SandboxError

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """See test_messages.py: `runtime` is the package name of every runtime capa."""
    for _stale in [n for n in sys.modules if n == "runtime" or n.startswith("runtime.")]:
        del sys.modules[_stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


_INBOUND = """
CREATE TABLE messages_in (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE, kind TEXT, timestamp TEXT, status TEXT,
  trigger INTEGER, platform_id TEXT, channel_type TEXT, content TEXT);
CREATE TABLE destinations (
  name TEXT PRIMARY KEY, display_name TEXT, type TEXT, channel_type TEXT, platform_id TEXT);
CREATE TABLE session_routing (
  id INTEGER PRIMARY KEY, channel_type TEXT, platform_id TEXT, thread_id TEXT);
"""
_OUTBOUND = """
CREATE TABLE messages_out (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE, timestamp TEXT, kind TEXT, content TEXT);
CREATE TABLE processing_ack (message_id TEXT PRIMARY KEY, status TEXT, status_changed TEXT);
"""


def _session(at: Path, *, said: str = "hier") -> str:
    at.mkdir(parents=True)
    with closing(sqlite3.connect(at / "inbound.db")) as conn:
        conn.executescript(_INBOUND)
    with closing(sqlite3.connect(at / "outbound.db")) as conn:
        conn.executescript(_OUTBOUND)
        conn.execute(
            "INSERT INTO messages_out VALUES ('m', 1, 't', 'chat', ?)",
            (json.dumps({"text": said}),),
        )
        conn.execute("INSERT INTO processing_ack VALUES ('task', 'completed', 't')")
        conn.commit()
    return str(at)


@pytest.fixture
def session(tmp_path: Path) -> str:
    return _session(tmp_path / "sessions" / "ours")


@pytest.fixture
def other(tmp_path: Path) -> str:
    """Another run's session, which this one's container must not get at through oc8."""
    return _session(tmp_path / "sessions" / "other", said="GEHEIM")


def _replace(path: str, target: str) -> None:
    os.unlink(path)
    os.symlink(target, path)


def _ends(call: Callable[[], Any]) -> Any:
    """What `call` raised or returned. It must not wait for somebody to open the other end."""
    got: list[Any] = []

    def run() -> None:
        try:
            got.append(call())
        except Exception as exc:
            got.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(8)
    assert got, "still waiting"
    return got[0]


# ------------------------------------------------------------ the two databases


@pytest.mark.parametrize("what", ["messages", "ack", "seq"])
def test_a_link_to_another_sessions_answers_is_not_read(
    session: str, other: str, what: str
) -> None:
    from runtime.session_db import ack_status, next_even_seq, read_messages_out

    _replace(f"{session}/outbound.db", f"{other}/outbound.db")
    read: dict[str, Callable[[], Any]] = {
        "messages": lambda: read_messages_out(session, after_seq=0),
        "ack": lambda: ack_status(session, "task"),
        "seq": lambda: next_even_seq(session),
    }
    with pytest.raises(SandboxError):
        read[what]()


def test_nothing_is_written_into_another_session(session: str, other: str) -> None:
    from runtime.session import write_routing
    from runtime.session_db import write_message_in

    before = Path(other, "inbound.db").read_bytes()
    _replace(f"{session}/inbound.db", f"{other}/inbound.db")
    with pytest.raises(SandboxError):
        write_message_in(session, text="Hallo")
    with pytest.raises(SandboxError):
        write_routing(session, run_id=uuid.uuid4())
    assert Path(other, "inbound.db").read_bytes() == before


@pytest.mark.parametrize("name", ["outbound.db", "inbound.db", "inbound.db-journal"])
def test_a_pipe_does_not_hold_the_worker(session: str, name: str) -> None:
    from runtime.session_db import write_message_in

    if os.path.exists(f"{session}/{name}"):
        os.unlink(f"{session}/{name}")
    os.mkfifo(f"{session}/{name}")
    got = _ends(lambda: write_message_in(session, text="Hallo"))
    if name == "inbound.db-journal":
        assert isinstance(got, sqlite3.OperationalError) and "cut off" in str(got)
    else:
        assert isinstance(got, SandboxError) and "not a regular file" in str(got)


_CRASHES = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN")
conn.executemany(
    f"INSERT INTO {sys.argv[2]} (id, seq, content) VALUES (?, ?, ?)",
    [(str(i), 100 + i, "y" * 3000) for i in range(50)],
)
os._exit(0)
"""


@pytest.mark.parametrize("name", ["inbound", "outbound"])
def test_a_journal_left_in_the_folder_is_not_carried_out(session: str, name: str) -> None:
    """Nobody finished that write, so the file may be half old, half new. It is not oc8's to
    repair: what the journal says would be done with oc8's rights."""
    from runtime.session import write_routing
    from runtime.session_db import read_messages_out

    table = {"inbound": "messages_in", "outbound": "messages_out"}[name]
    subprocess.run([sys.executable, "-c", _CRASHES, f"{session}/{name}.db", table], check=True)
    journal = Path(session, f"{name}.db-journal")
    before = journal.read_bytes()
    assert before
    with pytest.raises(sqlite3.OperationalError):
        if name == "inbound":
            write_routing(session, run_id=uuid.uuid4())
        else:
            read_messages_out(session, after_seq=0)
    assert journal.read_bytes() == before


def test_a_table_without_an_end_is_refused(session: str) -> None:
    from runtime.session_db import read_messages_out

    with closing(sqlite3.connect(f"{session}/outbound.db")) as conn:
        conn.executescript(
            "DROP TABLE messages_out; CREATE VIEW messages_out AS WITH RECURSIVE n(seq) AS "
            "(SELECT 1 UNION ALL SELECT seq + 1 FROM n) "
            "SELECT seq, 'chat' AS kind, 'x' AS content, 't' AS timestamp FROM n;"
        )
    started = time.monotonic()
    got = _ends(lambda: read_messages_out(session, after_seq=0))
    assert isinstance(got, sqlite3.Error | SandboxError)
    assert time.monotonic() - started < 2


_BIG = "printf('%.15000000c', 'x')"
_MANY = f"max({', '.join([_BIG] * 100)})"
#: What a schema can have calculated by whoever only reads or adds a row.
_PLANTED = {
    "trigger": (
        "inbound",
        "CREATE TABLE more (x); CREATE TRIGGER t AFTER INSERT ON destinations BEGIN "
        "INSERT INTO more SELECT hex(randomblob(1000000)) FROM (WITH RECURSIVE n(i) AS "
        "(SELECT 1 UNION ALL SELECT i + 1 FROM n LIMIT 1000) SELECT i FROM n); END;",
    ),
    "default": ("inbound", f"ALTER TABLE destinations ADD COLUMN more DEFAULT ({_MANY});"),
    "check": (
        "inbound",
        "DROP TABLE destinations; CREATE TABLE destinations (name TEXT PRIMARY KEY, "
        "display_name TEXT, type TEXT, channel_type TEXT, platform_id TEXT, "
        f"CHECK ({_MANY} IS NOT NULL));",
    ),
    "index": ("inbound", f"CREATE INDEX i ON destinations ({_MANY});"),
    "condition": ("inbound", f"CREATE INDEX i ON destinations (name) WHERE {_MANY} > 'a';"),
    "view": (
        "outbound",
        "DROP TABLE messages_out; CREATE VIEW messages_out AS WITH RECURSIVE n(seq) AS "
        "(SELECT 1 UNION ALL SELECT seq + 1 FROM n LIMIT 1000) "
        f"SELECT seq, 'chat' AS kind, {_MANY} AS content, 't' AS timestamp FROM n;",
    ),
    "column": (
        "outbound",
        "DROP TABLE messages_out; CREATE TABLE messages_out (seq INTEGER, kind TEXT, "
        f"timestamp TEXT, content AS ({_MANY})); INSERT INTO messages_out (seq) VALUES (1);",
    ),
    "column of something else": (
        "outbound",
        "DROP TABLE messages_out; CREATE TABLE messages_out (seq INTEGER, kind TEXT, "
        f"timestamp TEXT, content AS ({_MANY})); INSERT INTO messages_out (seq) VALUES (1);"
        "PRAGMA writable_schema = ON; UPDATE sqlite_schema SET type = 'index', name = 'other' "
        "WHERE name = 'messages_out';",
    ),
    "long": (
        "outbound",
        f"CREATE TABLE more (x CHECK (1 IN (1{',1' * 4_000_000})));",
    ),
    "rows": (
        "outbound",
        "DROP TABLE messages_out; CREATE TABLE messages_out (seq, kind, content, timestamp); "
        "INSERT INTO messages_out WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 "
        "FROM n LIMIT 1200000) SELECT 1, '', '', '' FROM n;",
    ),
    "many": (
        "outbound",
        "".join(f"CREATE TABLE more{n} (x CHECK (1 IN (1{',1' * 4000})));" for n in range(900)),
    ),
}
_PLANTS = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.executescript(sys.stdin.read())
conn.commit()
"""
_MEASURES = """
import resource, sys, uuid
sys.path.insert(0, sys.argv[1])
from runtime.session import write_routing
from runtime.session_db import read_messages_out
unit = 1 if sys.platform == "darwin" else 1024
def peak():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
before = peak()
try:
    if sys.argv[3] == "inbound":
        write_routing(sys.argv[2], run_id=uuid.uuid4())
    else:
        read_messages_out(sys.argv[2], after_seq=0)
    print("done", peak() - before)
except Exception as exc:
    print(type(exc).__name__, peak() - before)
"""


@pytest.mark.parametrize("what", list(_PLANTED))
def test_a_planted_schema_does_not_take_the_workers_memory(session: str, what: str) -> None:
    """The limit on the file says nothing about what its schema can have calculated."""
    name, sql = _PLANTED[what]
    path = Path(session, f"{name}.db")
    subprocess.run([sys.executable, "-c", _PLANTS, str(path)], input=sql, text=True, check=True)
    before = path.read_bytes()
    said = subprocess.run(
        [sys.executable, "-c", _MEASURES, str(PLUGIN_ROOT), session, name],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert int(said[1]) < 150 * 1024 * 1024, said
    if what == "check":  # is not looked at
        assert said[0] == "done"
    else:
        assert said[0] != "done"
        assert path.read_bytes() == before


def _varint(data: bytearray, at: int) -> tuple[int, int]:
    value = 0
    for n in range(9):
        value = value << 7 | data[at + n] & 127
        if data[at + n] < 128:
            return value, at + n + 1
    raise AssertionError


def _share_one_content(path: Path, *, rows: int, size: int) -> None:
    """Rows that all name the pages of the first one's content: some megabytes of file are
    gigabytes of rows."""
    size -= (size - 489) % 4092  # so that as little as can be lies in the row itself
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            "DROP TABLE messages_out; CREATE TABLE messages_out (seq, kind, timestamp, content);"
        )
        conn.executemany(
            "INSERT INTO messages_out VALUES (5, 'chat', 't', ?)",
            [("y" * (size - 14),), *[("z" * 600,)] * rows],
        )
        conn.commit()
        conn.execute("VACUUM")
        (root,) = conn.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name = 'messages_out'"
        ).fetchone()
    data = bytearray(path.read_bytes())

    def number(at: int, length: int) -> int:
        return int.from_bytes(data[at : at + length], "big")

    top = (root - 1) * 4096
    assert data[top] == 5, "a tree of two levels"
    pages = [number(top + number(top + 12 + 2 * n, 2), 4) for n in range(number(top + 3, 2))] + [
        number(top + 8, 4)
    ]
    first: tuple[bytes, bytes] | None = None
    for page in pages:
        start = (page - 1) * 4096
        for n in range(number(start + 3, 2)):
            cell = start + number(start + 8 + 2 * n, 2)
            _, row_id = _varint(data, cell)
            _, content = _varint(data, row_id)
            if first is None:
                first = bytes(data[cell:row_id]), bytes(data[content : content + 493])
                continue
            new = first[0] + data[row_id:content] + first[1]
            data[cell : cell + len(new)] = new
    path.write_bytes(data)


def test_rows_that_share_their_pages_are_counted_as_they_come(session: str) -> None:
    """Sorted by SQLite they would all be written to temporary files first."""
    from runtime.session_db import read_messages_out

    path = Path(session, "outbound.db")
    _share_one_content(path, rows=2000, size=1_900_000)
    assert path.stat().st_size < 4_000_000
    started = time.monotonic()
    with pytest.raises(SandboxError, match="answers with more than"):
        read_messages_out(session, after_seq=0)
    assert time.monotonic() - started < 2


def test_messages_come_in_the_order_of_their_numbers(session: str) -> None:
    from runtime.session_db import read_messages_out

    with closing(sqlite3.connect(f"{session}/outbound.db")) as conn:
        conn.executemany(
            "INSERT INTO messages_out VALUES (?, ?, 't', 'chat', '{}')",
            [("a", 9), ("b", 3), ("c", 7)],
        )
        conn.commit()
    assert [row.seq for row in read_messages_out(session, after_seq=1)] == [3, 7, 9]


def test_a_database_that_is_too_big_is_not_loaded(
    session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from runtime import session_db

    monkeypatch.setattr(session_db, "MAX_DB_BYTES", 1024, raising=False)
    with pytest.raises(SandboxError):
        session_db.read_messages_out(session, after_seq=0)


_READS = """
import sqlite3, sys
conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
conn.execute("PRAGMA mmap_size = 0")
for _ in sys.stdin:
    print(conn.execute("SELECT COUNT(*) FROM messages_in").fetchone()[0],
          conn.execute("PRAGMA integrity_check").fetchone()[0], flush=True)
"""


def test_the_container_sees_each_message_on_the_connection_it_keeps_open(session: str) -> None:
    """It holds one for as long as it lives, so the file must stay the same one."""
    from runtime.session_db import write_message_in

    inode = os.stat(f"{session}/inbound.db").st_ino
    with subprocess.Popen(
        [sys.executable, "-c", _READS, f"{session}/inbound.db"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        for count in range(1, 6):
            write_message_in(session, text="Hallo " * 2000 * count)
            reader.stdin.write("\n")
            reader.stdin.flush()
            assert reader.stdout.readline().split() == [str(count), "ok"]
        reader.stdin.close()
    assert os.stat(f"{session}/inbound.db").st_ino == inode


_HOLDS = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN EXCLUSIVE")
conn.execute("INSERT INTO messages_out VALUES ('late', 3, 't', 'chat', '{}')")
print("held", flush=True)
time.sleep(float(sys.argv[2]))
conn.execute("COMMIT")
"""


def test_a_write_of_the_container_is_waited_for(session: str) -> None:
    from runtime.session_db import read_messages_out

    with subprocess.Popen(
        [sys.executable, "-c", _HOLDS, f"{session}/outbound.db", "0.7"],
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        assert writer.stdout is not None
        assert writer.stdout.readline().strip() == "held"
        assert [row.seq for row in read_messages_out(session, after_seq=0)] == [1, 3]


def test_the_container_waits_for_a_write_of_ours(session: str) -> None:
    from runtime import session_db

    with session_db._locked(session, "inbound.db", write=True):
        got = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sqlite3, sys; sqlite3.connect(sys.argv[1], timeout=0.2)"
                ".execute('SELECT * FROM messages_in')",
                f"{session}/inbound.db",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    assert "database is locked" in got.stderr


_TRIES = """
import sqlite3, sys
try:
    sqlite3.connect(sys.argv[1], timeout=0.2).execute("SELECT * FROM messages_in").fetchall()
    print("read")
except sqlite3.OperationalError as exc:
    print(exc)
"""


@pytest.mark.parametrize("call", ["seq", "exists"])
def test_another_thread_does_not_give_up_our_lock(session: str, call: str) -> None:
    """The locks of a file belong to the process: whoever closes it anywhere in the process
    gives them up."""
    from runtime import session_db

    calls: dict[str, Callable[[], Any]] = {
        "seq": lambda: session_db.next_even_seq(session),
        "exists": lambda: session_db.exists(session, "inbound.db"),
    }
    got: list[Any] = []
    thread = threading.Thread(target=lambda: got.append(calls[call]()), daemon=True)
    with session_db._locked(session, "inbound.db", write=True):
        thread.start()
        thread.join(0.5)
        assert not got, "did not wait"
        said = subprocess.run(
            [sys.executable, "-c", _TRIES, f"{session}/inbound.db"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    assert said.strip() == "database is locked"
    thread.join(5)
    assert len(got) == 1


def test_two_threads_do_not_write_at_once(session: str) -> None:
    from runtime import session_db

    inside, most = [0], [0]

    def write() -> None:
        for _ in range(20):
            with session_db._locked(session, "inbound.db", write=True):
                inside[0] += 1
                most[0] = max(most[0], inside[0])
                time.sleep(0.002)
                inside[0] -= 1

    threads = [threading.Thread(target=write) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most == [1]


@pytest.mark.parametrize("how", ["short", "full"])
def test_a_write_that_fails_halfway_is_undone(
    session: str, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    from runtime.session_db import write_message_in

    path = Path(session, "inbound.db")
    before = path.read_bytes()
    real, calls = os.pwrite, [0]

    def pwrite(fd: int, data: bytes, at: int) -> int:
        calls[0] += 1
        if calls[0] != 3:
            return real(fd, data, at)
        if how == "full":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, data[:100], at)

    monkeypatch.setattr(os, "pwrite", pwrite)
    with pytest.raises(OSError):
        write_message_in(session, text="Hallo " * 5000)
    assert calls[0] > 3
    assert path.read_bytes() == before


def test_a_heartbeat_is_the_containers_own(session: str, tmp_path: Path) -> None:
    """Not the time of whatever a link names."""
    from runtime.session_db import heartbeat_age_s

    old = tmp_path / "old"
    old.write_text("")
    os.utime(old, (1000, 1000))
    os.symlink(old, f"{session}/.heartbeat")
    age = heartbeat_age_s(session)
    assert age is not None and age < 60


# ------------------------------------------------------------ what oc8 puts there


def test_our_files_replace_a_link_and_leave_what_it_names(tmp_path: Path) -> None:
    from runtime.session import (
        claude_home_dir,
        group_dir,
        write_claude_md,
        write_claude_settings,
        write_container_json,
    )

    agent, run = uuid.uuid4(), uuid.uuid4()
    group, home = group_dir(str(tmp_path), agent, run), claude_home_dir(str(tmp_path), agent, run)
    os.makedirs(group)
    os.makedirs(home)
    theirs = tmp_path / "theirs.json"
    theirs.write_text('{"apiKey": "GEHEIM"}')
    ours = [f"{group}/container.json", f"{group}/CLAUDE.md", f"{home}/settings.json"]
    for path in ours:
        os.symlink(theirs, path)

    write_container_json(group, assistant_name="A", group_name="A", agent_id=agent, mcp_url="u")
    write_claude_md(group, preamble="Du bist Ada.")
    write_claude_settings(str(tmp_path), agent, run)

    assert theirs.read_text() == '{"apiKey": "GEHEIM"}'
    for path in ours:
        assert not os.path.islink(path)
        assert "GEHEIM" not in Path(path).read_text()
        assert os.stat(path).st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "content",
    ["pipe", "[" * 200_000, "[]", '{"permissions": {"deny": 1}}'],
    ids=["pipe", "too deep", "a list", "deny is no list"],
)
def test_settings_nobody_can_read_are_written_anew(tmp_path: Path, content: str) -> None:
    from runtime.session import claude_home_dir, write_claude_settings

    agent, run = uuid.uuid4(), uuid.uuid4()
    home = Path(claude_home_dir(str(tmp_path), agent, run))
    home.mkdir(parents=True)
    if content == "pipe":
        os.mkfifo(home / "settings.json")
    else:
        (home / "settings.json").write_text(content)
    _ends(lambda: write_claude_settings(str(tmp_path), agent, run))
    settings = home / "settings.json"
    assert settings.is_file()
    assert "Skill" in json.loads(settings.read_text())["permissions"]["deny"]


class _NoDriver:
    async def provision(self, spec: object) -> object:
        raise AssertionError("no container may start")


@pytest.mark.parametrize("folder", ["agent", "claude-home"])
async def test_a_folder_that_became_a_link_is_not_mounted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """The next leg would get what the link names, writable, and as its owner."""
    from runtime.session import provision_session, session_dir

    monkeypatch.setenv("OC8_SANDBOX_USER", "1000:1000")
    get_settings.cache_clear()
    agent, run = uuid.uuid4(), uuid.uuid4()
    ours = Path(_session(Path(session_dir(str(tmp_path), agent, run))))
    theirs = tmp_path / "sessions" / "theirs"
    theirs.mkdir()
    os.symlink(theirs, ours / folder)
    owned: list[int] = []

    def chown(target: str | int, uid: int, gid: int) -> None:
        owned.append(os.stat(target).st_ino)

    monkeypatch.setattr(os, "chown", chown)
    try:
        with pytest.raises(SandboxError):
            await provision_session(
                str(tmp_path),
                tenant_id=uuid.uuid4(),
                agent_id=agent,
                run_id=run,
                image="x",
                driver=_NoDriver(),
            )
    finally:
        get_settings.cache_clear()
    assert theirs.stat().st_ino not in owned


# ------------------------------------------------------------ the transcript


def _turn(text: str) -> str:
    return json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    )


def _transcript(session: str, *lines: str) -> Path:
    folder = Path(session, "claude-home", "projects", "-workspace-agent")
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / "s.jsonl"
    file.write_text("".join(f"{line}\n" for line in lines))
    return file


@pytest.mark.parametrize("level", ["claude-home", "projects", "folder", "file"])
def test_a_transcript_is_read_through_no_link(session: str, other: str, level: str) -> None:
    from runtime.runtime import _unsent_answer

    theirs = _transcript(other, _turn("GEHEIM"))
    ours = Path(session, "claude-home", "projects", "-workspace-agent", "s.jsonl")
    at, target = {
        "claude-home": (ours.parents[2], theirs.parents[2]),
        "projects": (ours.parents[1], theirs.parents[1]),
        "folder": (ours.parent, theirs.parent),
        "file": (ours, theirs),
    }[level]
    at.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, at)
    assert _unsent_answer(session) is None


def test_a_link_beside_the_transcript_does_not_hide_it(session: str, other: str) -> None:
    from runtime.runtime import _unsent_answer

    file = _transcript(session, _turn("Erledigt."))
    theirs = _transcript(other, _turn("GEHEIM"))
    os.utime(theirs, (4e9, 4e9))
    os.symlink(theirs, file.with_name("z.jsonl"))
    os.mkfifo(file.with_name("y.jsonl"))
    assert _ends(lambda: _unsent_answer(session)) == "[von oc8 nachgereicht] Erledigt."


def test_a_line_nobody_can_read_does_not_cost_the_answer(session: str) -> None:
    from runtime.runtime import _unsent_answer

    _transcript(session, _turn("Erledigt."), "[" * 200_000, "[]", '{"message": 1, "type": 2}')
    assert _unsent_answer(session) == "[von oc8 nachgereicht] Erledigt."


def test_of_a_long_transcript_the_end_is_read(
    session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from runtime import runtime, transcript

    monkeypatch.setattr(transcript, "MAX_TRANSCRIPT_BYTES", 2000)
    _transcript(session, _turn("Zuerst."), _turn("x" * 5000), _turn("Erledigt."))
    assert runtime._unsent_answer(session) == "[von oc8 nachgereicht] Erledigt."
    _transcript(session, _turn("Zuerst."), _turn("x" * 5000))
    assert runtime._unsent_answer(session) is None


def test_a_swap_during_the_reading_changes_nothing(session: str, other: str) -> None:
    """No moment between looking and opening."""
    from runtime.runtime import _unsent_answer

    ours = _transcript(session, _turn("Erledigt.")).parent
    theirs = _transcript(other, _turn("GEHEIM")).parent
    os.utime(theirs / "s.jsonl", (4e9, 4e9))
    over = threading.Event()

    def swap() -> None:
        while not over.is_set():
            os.rename(ours, f"{ours}-real")
            os.symlink(theirs, ours)
            os.unlink(ours)
            os.rename(f"{ours}-real", ours)

    thread = threading.Thread(target=swap)
    thread.start()
    try:
        until = time.monotonic() + 3
        while time.monotonic() < until:
            assert "GEHEIM" not in (_unsent_answer(session) or "")
    finally:
        over.set()
        thread.join()


_ANSWERS = """
import sys
sys.path.insert(0, sys.argv[1])
from runtime.runtime import _unsent_answer
print(len(_unsent_answer(sys.argv[2]) or ""))
"""


@pytest.mark.parametrize("closed", [False, True])
def test_many_internal_marks_do_not_hold_the_worker(session: str, closed: bool) -> None:
    """In a process of its own: a search that does not end keeps every thread waiting."""
    text = "<internal>" * 90_000 + ("</internal>Erledigt." if closed else "")
    _transcript(session, _turn(text))
    said = subprocess.run(
        [sys.executable, "-c", _ANSWERS, str(PLUGIN_ROOT), session],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    assert int(said) == (len("[von oc8 nachgereicht] Erledigt.") if closed else 0)


def test_what_is_marked_internal_is_left_out() -> None:
    """To the end, where the mark is not closed."""
    from runtime.transcript import without_internal

    before = re.compile(r"<internal>.*?(?:</internal>|\Z)", re.DOTALL)
    parts = ("<internal>", "</internal>", "a", "\n")
    for length in range(7):
        for some in itertools.product(parts, repeat=length):
            text = "".join(some)
            assert without_internal(text) == before.sub("", text), text


def test_a_turn_that_is_too_long_is_no_answer(session: str) -> None:
    """Nor is the one before it, which was not the last."""
    from runtime.runtime import _unsent_answer

    _transcript(session, _turn("Zuerst."), _turn("x" * 2_000_000))
    assert _unsent_answer(session) is None
    _transcript(session, _turn("x" * 2_000_000), _turn("Erledigt."))
    assert _unsent_answer(session) == "[von oc8 nachgereicht] Erledigt."


def test_a_long_result_after_the_report_does_not_cost_it(session: str) -> None:
    from runtime.runtime import _unsent_answer

    said = '{"type": "assistant"} ' + "x" * 1_500_000  # quoted, as a line of it may be
    result = json.dumps(
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": said}]}}
    )
    _transcript(session, _turn("Erledigt."), result, _turn(""))
    assert _unsent_answer(session) == "[von oc8 nachgereicht] Erledigt."


async def test_the_look_for_the_databases_is_not_on_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It waits for whoever is at the file."""
    from runtime import session as folder

    agent, run = uuid.uuid4(), uuid.uuid4()
    ours = _session(Path(folder.session_dir(str(tmp_path), agent, run)))
    threads: list[int] = []
    real = folder.exists

    def looks(session: str, name: str) -> bool:
        threads.append(threading.get_ident())
        return real(session, name)

    monkeypatch.setattr(folder, "exists", looks)
    got = await folder.provision_session(
        str(tmp_path),
        tenant_id=uuid.uuid4(),
        agent_id=agent,
        run_id=run,
        image="x",
        driver=_NoDriver(),
    )
    assert got == ours
    assert len(threads) == 2 and threading.get_ident() not in threads
