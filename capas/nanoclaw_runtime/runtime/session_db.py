"""oc8's half of nanoclaw's session-DB protocol (docs/db-session.md).

Only INSERT/SELECT on documented columns -- the schema itself is nanoclaw's, and
a contract test pins that assumption to the real image.

The parity rule matters more than it looks: `seq` is the agent-facing message id,
the host writes even values and the container odd ones, and NOTHING in the schema
enforces it. Two rows with the same seq would break message editing, so the next
value is always computed across BOTH tables.

The container can replace every entry of the session folder at any time, and SQLite opens
files by name: it follows links, and it carries out what a journal beside the database says,
with this process's rights. So it opens nothing here. oc8 opens the file itself
(`oc8.sandbox.shared_files`), takes the locks SQLite takes, and SQLite works on the bytes in
memory. What is written goes back into the same file under the same lock, because the
container keeps a connection to it open.
"""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import os
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from typing import Any, NamedTuple
from weakref import WeakValueDictionary

from oc8.sandbox.shared_files import NotPlainError, open_file, open_folder

#: The single name for "the oc8 operator" on both legs of the round trip: the
#: `destinations` row the agent may answer to, the sender it sees on an inbound
#: message, and the name the delivery instruction tells it to address. The
#: harness matches the `<message to="...">` target against the destinations
#: table by exact name, so a second word for the same party is a dropped answer.
ROUTE_NAME = "operator"
#: nanoclaw's `channel_type` for this host. Paired with the run id as
#: `platform_id`, it is what `findByRouting` resolves back to ROUTE_NAME.
CHANNEL_TYPE = "oc8"


class OutRow(NamedTuple):
    seq: int
    kind: str
    content: str
    timestamp: str


#: The bytes SQLite locks (https://sqlite.org/fileformat2.html#the_lock_byte_page): readers
#: hold SHARED, who is about to write RESERVED, who writes PENDING and all of SHARED.
_PENDING, _RESERVED, _SHARED, _SHARED_SIZE = 0x40000000, 0x40000001, 0x40000002, 510
#: How long a lock is waited for, and how long one query may take.
_WAIT_S = 5.0
#: A session's database has some kilobytes. More than this is not loaded, nor returned, and
#: it does not grow beyond it.
MAX_DB_BYTES = 16 * 1024 * 1024
#: No message comes near it.
_MAX_VALUE = 4 * 1024 * 1024
_CHUNK = 4096
#: What a schema may have: nanoclaw's has seven statements, the longest some 1,400 characters
#: long. SQLite takes about fifty times a statement's length to hold it.
_MAX_STATEMENT = 10_000
_SCHEMA_STEPS = 1000
_PLAIN = ("CREATE TABLE ", "CREATE INDEX ", "CREATE UNIQUE INDEX ")

#: One lock per database file somebody in this process is at.
_in_use: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
_in_use_lock = threading.Lock()


@contextmanager
def _alone(session: str, name: str) -> Iterator[None]:
    """Keeps the other threads away from the file. SQLite's locks belong to the process: they
    do not hold between threads, and closing any descriptor of the file gives them all up.
    So nobody opens a database without this."""
    with _in_use_lock:
        lock = _in_use.setdefault(os.path.join(session, name), threading.Lock())
    if not lock.acquire(timeout=_WAIT_S):
        raise sqlite3.OperationalError(f"{name} is locked")
    try:
        yield
    finally:
        lock.release()


def exists(session: str, name: str) -> bool:
    with _alone(session, name):
        try:
            os.close(open_file(session, name))
        except FileNotFoundError:
            return False
    return True


def _lock(fd: int, kind: int, start: int, size: int = 1) -> bool:
    try:
        fcntl.lockf(fd, kind | fcntl.LOCK_NB, size, start)
    except (BlockingIOError, PermissionError):
        return False
    return True


def _is_half_written(session: str, name: str, fd: int) -> bool:
    """Whether a journal lies there that nobody is working with any more: a write was cut
    off. Under the SHARED lock."""
    folder = open_folder(session)
    try:
        # Not looked at under RESERVED unless there is one: that lock keeps writers waiting.
        for sure in (False, True):
            if sure and not _lock(fd, fcntl.LOCK_SH, _RESERVED):
                return False
            try:
                journal = os.stat(f"{name}-journal", dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if stat.S_ISREG(journal.st_mode) and journal.st_size == 0:
                return False
        return True
    finally:
        fcntl.lockf(fd, fcntl.LOCK_UN, 1, _RESERVED)
        os.close(folder)


@contextmanager
def _locked(session: str, name: str, *, write: bool = False) -> Iterator[int]:
    """The database file `name`, locked as SQLite would. FileNotFoundError without one."""
    with _alone(session, name):
        fd = open_file(session, name, os.O_RDWR if write else os.O_RDONLY)
        try:
            _wait_for(session, name, fd, write=write)
            yield fd
        finally:
            os.close(fd)  # and with it the locks


def _wait_for(session: str, name: str, fd: int, *, write: bool) -> None:
    kind = fcntl.LOCK_EX if write else fcntl.LOCK_SH
    until = time.monotonic() + _WAIT_S
    while not (_lock(fd, kind, _PENDING) and _lock(fd, kind, _SHARED, _SHARED_SIZE)):
        fcntl.lockf(fd, fcntl.LOCK_UN, 1, _PENDING)
        if time.monotonic() > until:
            raise sqlite3.OperationalError(f"{name} is locked")
        time.sleep(0.02)
    if not write:
        fcntl.lockf(fd, fcntl.LOCK_UN, 1, _PENDING)
    if _is_half_written(session, name, fd):
        raise sqlite3.OperationalError(f"a write to {name} was cut off")


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _check_schema(conn: sqlite3.Connection, name: str) -> None:
    """Refuse a schema that has anything calculated: a view, a trigger, a virtual table, an
    expression as a column, a default, an index or its condition. nanoclaw's has none, and
    no limit of SQLite's covers the memory they take."""
    # The first statement makes SQLite read the schema. That much of it, and no more.
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_STATEMENT)
    conn.set_progress_handler(lambda: True, _SCHEMA_STEPS)
    statements = [sql for (sql,) in conn.execute("SELECT sql FROM sqlite_schema")]
    conn.set_progress_handler(None, 0)
    plain = all(sql is None or sql.startswith(_PLAIN) for sql in statements)
    # What SQLite made of it, not what the entries say they are.
    for schema, table, *_ in conn.execute("PRAGMA table_list").fetchall() if plain else ():
        if schema != "main":
            continue
        for *_, default, _, hidden in conn.execute(f"PRAGMA main.table_xinfo({_quoted(table)})"):
            plain &= not hidden and "(" not in (default or "")
        for _, index, _, _, partial in conn.execute(f"PRAGMA main.index_list({_quoted(table)})"):
            columns = conn.execute(f"PRAGMA main.index_xinfo({_quoted(index)})").fetchall()
            plain &= not partial and all(column != -2 for _, column, *_ in columns)
    if not plain:
        raise NotPlainError(f"{name} has more than plain tables")
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE)


def _load(fd: int, name: str) -> tuple[bytes, sqlite3.Connection]:
    """The bytes of a database and a connection to a copy of it in memory. Its content is
    the container's: no function it names is called, and no query goes on for ever."""
    if os.fstat(fd).st_size > MAX_DB_BYTES:
        raise NotPlainError(f"{name} has more than {MAX_DB_BYTES} bytes")
    # Not closed, nor a duplicate of it: that would give up the locks.
    with open(fd, "rb", closefd=False) as file:
        data = file.read(MAX_DB_BYTES + 1)
    conn = sqlite3.connect(":memory:")
    try:
        if data:
            conn.deserialize(data)
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        _check_schema(conn, name)
        for setting in ("trusted_schema = OFF", "cell_size_check = ON"):
            conn.execute(f"PRAGMA {setting}")
        # They calculate too. The schema has one, on a value oc8 always gives as it must be.
        conn.execute("PRAGMA ignore_check_constraints = ON")
        (page,) = conn.execute("PRAGMA page_size").fetchone()
        conn.execute(f"PRAGMA max_page_count = {MAX_DB_BYTES // page}")
        until = time.monotonic() + _WAIT_S
        conn.set_progress_handler(lambda: time.monotonic() > until, 1000)
    except BaseException:
        conn.close()
        raise
    return data, conn


def _query(session: str, name: str, sql: str, args: Sequence[Any] = ()) -> list[Any] | None:
    """The rows, or None without the database. `sql` must not sort: rows can share their
    pages, so a small file can have gigabytes of them, and SQLite would write them all to
    temporary files before the first one is counted here."""
    try:
        with _locked(session, name) as fd:
            _, conn = _load(fd, name)
    except FileNotFoundError:
        return None
    rows, size = [], 0
    with closing(conn):
        for row in conn.execute(sql, args):
            size += sys.getsizeof(row) + sum(map(sys.getsizeof, row))
            if size > MAX_DB_BYTES:
                raise NotPlainError(f"{name} answers with more than {MAX_DB_BYTES} bytes")
            rows.append(row)
    return rows


def _write_back(fd: int, before: bytes, after: bytes) -> None:
    """Make the file `after`, or leave it as it was."""

    def put(data: bytes, there: bytes) -> None:
        # The first page last: it says how many there are.
        for start in reversed(range(0, len(data), _CHUNK)):
            chunk = data[start : start + _CHUNK]
            if chunk != there[start : start + _CHUNK] and os.pwrite(fd, chunk, start) != len(chunk):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        os.fsync(fd)

    try:
        put(after, before)
    except BaseException:
        # Its old pages are there already, so this needs no space.
        put(before, after)
        os.ftruncate(fd, len(before))
        raise


def change_inbound(session: str, *statements: tuple[str, Sequence[Any]]) -> None:
    """Carry out all `statements` on inbound.db, which only oc8 writes."""
    name = "inbound.db"
    with _locked(session, name, write=True) as fd:
        before, conn = _load(fd, name)
        with closing(conn):
            with conn:
                for sql, args in statements:
                    conn.execute(sql, args)
            after = conn.serialize()
        _write_back(fd, before, after)


def _now() -> str:
    return dt.datetime.now(tz=dt.UTC).isoformat()


def next_even_seq(session: str) -> int:
    """Next even seq, past the highest value in EITHER table."""
    highest = 0
    for name, table in (("inbound.db", "messages_in"), ("outbound.db", "messages_out")):
        # `table` is one of two fixed literals above, never user input.
        for row in _query(session, name, f"SELECT MAX(seq) FROM {table}") or ():
            highest = max(highest, int(row[0] or 0))
    return highest + 2 if highest % 2 == 0 else highest + 1


def write_message_in(
    session: str,
    *,
    text: str,
    sender: str = ROUTE_NAME,
    channel_type: str | None = None,
    platform_id: str | None = None,
) -> str:
    """Write one task/steering message for the agent. Returns its id.

    `channel_type`/`platform_id` are NOT optional decoration -- they are the
    host's half of nanoclaw's routing contract, and omitting them silently
    breaks delivery (verified live). The runner renders each inbound message's
    ``from="..."`` attribute via `findByRouting(channel_type, platform_id)`
    against the `destinations` table; with both NULL the lookup misses, no
    `from` attribute is emitted, and the model -- told to "reply to the
    destination it came from" -- has to guess a name off the visible sender.
    It guessed `oc8`, the destination is `operator`, and the harness dropped
    the answer as an unknown destination while still acking the batch
    `completed`: a run that "succeeds" with no output. The same columns are
    also copied onto every outbound row by `extractRouting`, so leaving them
    NULL strips routing from the replies too.

    `sender` defaults to the same name for the same reason: it is what the
    model sees as the sender, so it must be the destination's name and not a
    second word for the same party.

    The seq is computed BEFORE the write lock is taken: `next_even_seq` waits for the
    same lock.
    """
    message_id = str(uuid.uuid4())
    seq = next_even_seq(session)
    content = json.dumps(
        {"sender": sender, "senderId": sender, "text": text, "isFromMe": False},
        ensure_ascii=False,
    )
    change_inbound(
        session,
        (
            "INSERT INTO messages_in"
            " (id, seq, kind, timestamp, status, trigger, channel_type, platform_id, content) "
            "VALUES (?, ?, 'chat', ?, 'pending', 1, ?, ?, ?)",
            (message_id, seq, _now(), channel_type, platform_id, content),
        ),
    )
    return message_id


def read_messages_out(session: str, *, after_seq: int) -> list[OutRow]:
    rows = _query(
        session,
        "outbound.db",
        "SELECT seq, kind, content, timestamp FROM messages_out WHERE seq > ?",
        (after_seq,),
    )
    return sorted(OutRow(int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows or ())


def ack_status(session: str, message_id: str) -> str | None:
    """processing|completed|failed, or None while the container has not touched it."""
    rows = _query(
        session,
        "outbound.db",
        "SELECT status FROM processing_ack WHERE message_id = ? LIMIT 1",
        (message_id,),
    )
    return str(rows[0][0]) if rows else None


def heartbeat_age_s(session: str, *, since: float | None = None) -> float | None:
    """Seconds since the container last touched .heartbeat, or None if never.

    `since` is this run's wall-clock start. A heartbeat older than that was NOT
    written by this run's container, so it says nothing about whether that
    container is alive -- and treating it as a reading is actively harmful: it
    is instantly "stale", so the caller's stale-heartbeat watchdog kills a
    perfectly healthy run seconds after it starts. Observed live: a session
    folder created at 03:40 already held a `.heartbeat` stamped 03:24, and the
    run was failed as "the agent container stopped responding" 5s in, with a
    reported age of 942s. Returning None instead puts that case back under the
    caller's startup grace, which is exactly the "no heartbeat yet" state it
    really is.

    Wall clock, not monotonic, because it is compared against an mtime -- and
    the two agree here: the container writes the file through the same bind
    mount the host reads, with no measurable clock skew (verified: 0.1s).
    """
    path = os.path.join(session, ".heartbeat")
    try:
        mtime = os.lstat(path).st_mtime
    except OSError:
        return None
    if since is not None and mtime < since:
        return None
    return max(0.0, time.time() - mtime)
