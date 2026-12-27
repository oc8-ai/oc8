"""Who wrote to whom, when and what about: the inbox and the sent folder over IMAP.

Folders are opened with EXAMINE and mails are asked for their envelope alone, so nothing is
marked as read and no text of a mail comes here. An error holds a class, never what a
server wrote.

`imaplib` blocks, so each reading has a thread, page by page. Whoever stops waiting cuts
its connection, which ends the wait in the thread too."""

from __future__ import annotations

import asyncio
import datetime as dt
import imaplib
import importlib.util
import logging
import re
import socket
from collections.abc import AsyncIterator, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from types import ModuleType
from typing import Any, Final

from oc8.world.own.contract import (
    MOST_PEOPLE,
    LoginRefused,
    NoMailbox,
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    Participant,
    ResyncRequired,
    Role,
    Window,
)

logger = logging.getLogger(__name__)


def _poller() -> ModuleType:
    """`events/source.py`, whose rule for hosts and whose client this feed uses. By its
    path: as `events.source` it would stay behind in core, where other capas have one."""
    path = Path(__file__).resolve().parents[1] / "events" / "source.py"
    spec = importlib.util.spec_from_file_location("oc8_capa_email_source", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_source: Final = _poller()
mailbox: Final = _source.mailbox

PAGE_SIZE: Final = 500
#: Mails looked through by one search. `imaplib` takes no line of over a million
#: characters, and an answer has up to eleven for each.
SEARCHED_AT_ONCE = 50_000
#: Of one folder, whatever its server says: mails looked through, and mails read. Far more
#: than anybody has or gets in 90 days. Of a larger one the newest are read.
_MOST_THERE = 5_000_000
_MOST_FOUND = 500_000
_HIGHEST_UID: Final = 2**32 - 1
#: Of one reading, to get round mails that a server does not hand over.
_RECONNECTS: Final = 20
_GOODBYE_S: Final = 1.0
#: A sender chooses how much a mail says of itself, and some such mails must neither fill
#: the memory nor stop the feed. So of each only so many bytes are looked at, and of one
#: text in it.
_MOST_RECORD: Final = 100_000
#: Of what comes after one command. Of 500 healthy mails 200 may each say 50,000 bytes.
_MOST_KEPT = 10_000_000 + _MOST_RECORD
_MOST_TEXT: Final = 8000
#: Decoding a name or a subject takes the square of its length. Core keeps 500 characters,
#: which encoded are fewer than these. And of the names of one mail together.
_MOST_ENCODED: Final = 4000
_MOST_NAMES: Final = 20_000
_ABOUT: Final = "(UID INTERNALDATE ENVELOPE)"

Item = OwnChange | OwnGone | OwnToken


class MailboxFailed(Exception):
    """The mailbox cannot be read now."""


class _Refused(Exception):
    """The server says NO to a command, and the connection goes on."""


class Mail:
    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[Item]:
        reading = _Reading(login.fields, token, window)
        # Its own, so a slow server keeps nobody else waiting; core reads few at once. And
        # never used again: OpenSSL keeps the error of a broken connection by thread, where
        # the next connection would find it.
        thread = ThreadPoolExecutor(1, thread_name_prefix="own-imap")
        loop = asyncio.get_running_loop()
        try:
            while (page := await loop.run_in_executor(thread, reading.page)) is not None:
                for item in page:
                    yield item
        except asyncio.CancelledError:
            reading.cut()
            raise
        finally:
            # Nobody waits for it: it may have to wait for the server.
            thread.submit(reading.end)
            thread.shutdown(wait=False)


class _Reading:
    """One reading of a mailbox, over one connection as long as that lasts."""

    def __init__(
        self, fields: Mapping[str, str], token: dict[str, Any] | None, window: Window
    ) -> None:
        self._fields = fields
        #: By folder `uidvalidity` and `last_uid`, the last one read.
        self._at: dict[str, dict[str, int]] = {**(token or {})}
        self._window = window
        self._pages = self._read()
        self._is_cut = False
        self._session: Any = None
        self._conn: Any = None
        self._reconnects = 0
        self._folder = ""

    def page(self) -> list[Item] | None:
        """What comes next, with the token after it; None at the end."""
        try:
            return next(self._pages, None)
        except (LoginRefused, NoMailbox, ResyncRequired):
            raise
        except Exception as exc:
            raise MailboxFailed(type(exc).__name__) from None

    def end(self) -> None:
        self._pages.close()

    def cut(self) -> None:
        """From another thread: whatever waits for the server waits no more."""
        self._is_cut = True
        if self._conn is not None:
            with suppress(Exception):
                self._conn.sock.shutdown(socket.SHUT_RDWR)

    # ------------------------------------------------------------------ in the thread

    def _read(self) -> Generator[list[Item]]:
        try:
            self._open()
            folders = self._folders()
            self._at = {name: self._at[name] for name in folders if name in self._at}
            for folder in folders:
                uidvalidity, there = self._examine(folder)
                at = self._at.get(folder) or {"uidvalidity": uidvalidity, "last_uid": 0}
                if at["uidvalidity"] != uidvalidity:
                    # Its uids name other mails, and nothing says which are the same.
                    raise ResyncRequired
                self._folder = folder
                uids = self._new(there, at["last_uid"])
                for start in range(0, max(len(uids), 1), PAGE_SIZE):
                    some = uids[start : start + PAGE_SIZE]
                    items: list[Item] = [*self._entries(some, uidvalidity)]
                    last = some[-1] if some else at["last_uid"]
                    self._at[folder] = {"uidvalidity": uidvalidity, "last_uid": last}
                    yield [*items, OwnToken({**self._at})]
        finally:
            self._close()

    def _open(self) -> None:
        try:
            account = mailbox.Account.from_fields(self._fields)
        except mailbox.MailError:
            raise LoginRefused from None
        session = mailbox.imap_session(account, _source.guard)
        try:
            self._conn = session.__enter__()
        except mailbox.MailError as exc:
            if exc.reason == "auth":
                raise LoginRefused from None
            raise
        self._session, self._account = session, account
        self._reader = _Reader(self._conn.file)
        self._conn.read, self._conn.readline = self._reader.read, self._reader.readline
        if self._is_cut:
            raise TimeoutError

    def _close(self) -> None:
        session, conn = self._session, self._conn
        self._session = self._conn = None
        if session is None:
            return
        with suppress(Exception):
            # It is asked to end, but hardly waited for.
            conn.sock.settimeout(_GOODBYE_S)
            self._reader.begin()
            session.__exit__(None, None, None)
        with suppress(Exception):
            # It may not have come that far.
            conn.shutdown()

    @contextmanager
    def _command(self, *, cuts: bool = False) -> Iterator[Any]:
        self._reader.begin(cuts=cuts)
        try:
            yield self._conn
        finally:
            # What nobody asked for would pile up there.
            self._conn.untagged_responses.clear()

    def _folders(self) -> list[str]:
        """The inbox, and the sent folder if there is one."""
        with self._command() as conn:
            folders = mailbox._folders(conn)
        known = [(one["name"], one["special_use"], None) for one in folders]
        # "-" keeps no copy of what an agent sends, and names no folder.
        chosen = mailbox.listed_folder(known, self._account.sent_folder)
        sent = chosen[0] if chosen is not None else mailbox.sent_folder_of(folders)
        sent = mailbox.canonical_folder(sent or "")
        return ["INBOX", *([sent] if sent not in ("", "INBOX") else [])]

    def _examine(self, folder: str) -> tuple[int, int]:
        """Its UIDVALIDITY, and how many mails it has."""
        with self._command() as conn:
            typ, said = conn.select(mailbox._folder_arg(folder), readonly=True)
            _, uidvalidity = conn.response("UIDVALIDITY")
        if typ != "OK":
            if folder == "INBOX" and b"[NONEXISTENT]" in (said[0] or b"").upper():
                raise NoMailbox
            raise _Refused
        return int(uidvalidity[0]), int(said[0] or 0)

    def _new(self, there: int, last: int) -> list[int]:
        # The server goes by days, in its own zone.
        since = (self._window.since - dt.timedelta(days=1)).date().isoformat()
        which = f"UID {last + 1}:* UNDELETED SINCE {mailbox._imap_date(since)}"
        found: set[int] = set()
        end = max(there - _MOST_THERE, 0)
        is_short = end > 0
        # From the end: a mail that is deleted meanwhile moves the later ones forward.
        for to in range(there, end, -SEARCHED_AT_ONCE):
            if len(found) >= _MOST_FOUND:
                is_short = True
                break
            first = max(to - SEARCHED_AT_ONCE, end) + 1
            part = f"{first}:{to} " if there > SEARCHED_AT_ONCE else ""
            with self._command() as conn:
                typ, data = conn.uid("SEARCH", part + which)
            if typ != "OK":
                raise _Refused
            # Without a part, mails that came meanwhile may be among them.
            found |= _uids(data, to - first + 1 if part else SEARCHED_AT_ONCE)
        uids = sorted(uid for uid in found if uid > last)
        if is_short or len(uids) > _MOST_FOUND:
            logger.warning("own: a folder is too large, only its newest mails are read")
        return uids[-_MOST_FOUND:]

    def _entries(self, uids: Sequence[int], uidvalidity: int) -> list[OwnChange]:
        entries: list[OwnChange] = []
        odd = 0
        for record in self._fetched(uids, uidvalidity) if uids else ():
            if self._is_cut:
                raise TimeoutError
            if record is None:
                odd += 1
                continue
            try:
                said = _said(record)
                if "ENVELOPE" not in said:
                    # That its flags changed, unasked.
                    continue
                if (uid := int(said["UID"])) not in uids:
                    continue
                there = str(mailbox.ImapId(self._folder, uidvalidity, uid))
                entries.append(_entry(there, said, outgoing=self._folder != "INBOX"))
            except (IndexError, KeyError, OverflowError, TypeError, ValueError):
                odd += 1
        if odd:
            logger.warning("own: %d mails that cannot be read were left out", odd)
        return entries

    def _fetched(self, uids: Sequence[int], uidvalidity: int) -> Iterator[bytes | None]:
        """What the server says of these, and None for each it does not hand over: one that
        is too much for it must not stop all the others."""
        try:
            records = self._fetch(uids, _ABOUT)
        except _Refused:
            pass
        except imaplib.IMAP4.error:
            self._reconnect(uidvalidity)
        else:
            yield from records
            return
        if len(uids) == 1:
            # If it is silent about anything else too, it is not the mail.
            self._fetch(uids, "(UID INTERNALDATE)")
            yield None
            return
        half = len(uids) // 2
        yield from self._fetched(uids[:half], uidvalidity)
        yield from self._fetched(uids[half:], uidvalidity)

    def _reconnect(self, uidvalidity: int) -> None:
        self._close()
        self._reconnects += 1
        if self._reconnects > _RECONNECTS:
            raise MailboxFailed
        self._open()
        if self._examine(self._folder)[0] != uidvalidity:
            raise ResyncRequired

    def _fetch(self, uids: Sequence[int], what: str) -> list[bytes]:
        """An answer for each mail, up to a little more than `_MOST_RECORD`. `imaplib` cuts
        it up at its literals, and what comes after the last one is no pair."""
        with self._command(cuts=True) as conn:
            typ, data = conn.uid("FETCH", _ranges(uids), what)
        if typ != "OK":
            raise _Refused
        records, record = [], bytearray()
        for item in data:
            if isinstance(item, tuple):
                if len(record) <= _MOST_RECORD:
                    line, text = item
                    # Its length may be another now.
                    record += b"%s{%d}\r\n%s" % (line[: line.rindex(b"{")], len(text), text)
            elif item is not None:
                if len(record) <= _MOST_RECORD:
                    record += item
                records.append(bytes(record))
                record = bytearray()
        return records


class _Reader:
    """In place of `IMAP4.read` and `IMAP4.readline`, which hold whatever comes. Whatever a
    server says, the connection ends when more than `_MOST_KEPT` is held of what came since
    the last command. So that one mail does not lead there, of a FETCH only so much is
    held of each text and record; the end of a record is found all the same."""

    def __init__(self, file: Any) -> None:
        self._file = file
        self.begin()

    def begin(self, *, cuts: bool = False) -> None:
        """Before each command. `cuts`: only the beginning of what is long is wanted."""
        self._cuts = cuts
        self._kept = self._record = 0
        self._goes_on = False

    def read(self, size: int) -> bytes:
        wanted = min(size, _MOST_TEXT) if self._cuts else size
        self._hold(wanted)
        kept: bytes = self._file.read(wanted)
        self._drop(size - len(kept))
        return kept

    def readline(self) -> bytes:
        if not self._goes_on:
            self._record = 0
        line, literal = self._line()
        # Beside what it holds, each piece takes some room of its own.
        self._hold(len(line) + 200)
        if self._cuts and literal is not None and self._record > _MOST_RECORD:
            line = line[: line.rindex(b"{")] + _CUT + b"\r\n"
            while literal is not None:
                self._drop(literal)
                _, literal = self._line()
        self._goes_on = literal is not None
        return line

    def _hold(self, size: int) -> None:
        self._record += size
        self._kept += size
        if self._kept > _MOST_KEPT:
            raise imaplib.IMAP4.abort

    def _drop(self, size: int) -> None:
        while size > 0:
            dropped = len(self._file.read(min(size, 65536)))
            if not dropped:
                raise imaplib.IMAP4.abort
            size -= dropped

    def _line(self) -> tuple[bytes, int | None]:
        """Its beginning and its end, which says how long a literal after it is."""
        longest = _MOST_RECORD if self._cuts else _MOST_KEPT
        line: bytes = self._file.readline(longest + 1)
        end = line
        while self._cuts and end and not end.endswith(b"\n"):
            end = end[-32:] + self._file.readline(65536)
            if len(end) <= 32:
                raise imaplib.IMAP4.abort
        found = _LITERAL_NEXT.search(end)
        return line if end is line else line + end[-32:], int(found[1]) if found else None


_LITERAL_NEXT: Final = re.compile(rb"\{(\d+)\}\r\n$")
#: Ends a record whose rest was dropped. IMAP knows no such character.
_CUT: Final = b"\0"


def _uids(data: Iterable[bytes | None], most: int) -> set[int]:
    """What a search found. A server that names what cannot be there is not believed."""
    said = b" ".join(one or b"" for one in data)
    # A uid has ten digits at most. Cut into numbers it takes many times the room.
    if len(said) > 11 * most:
        raise MailboxFailed
    uids = {int(uid) for uid in said.split()}
    if len(uids) > most or not all(0 < uid <= _HIGHEST_UID for uid in uids):
        raise MailboxFailed
    return uids


def _ranges(uids: Sequence[int]) -> str:
    """`5:7,9`: a server takes no line of any length."""
    ranges: list[list[int]] = []
    for uid in uids:
        if ranges and ranges[-1][1] == uid - 1:
            ranges[-1][1] = uid
        else:
            ranges.append([uid, uid])
    return ",".join(f"{first}:{last}" if last > first else f"{first}" for first, last in ranges)


# ------------------------------------------------------------------ what is in an answer


def _said(record: bytes) -> dict[str, Any]:
    """`5 (UID 7 ENVELOPE (...))` by name. Read whole: a sender may write such words too."""
    is_cut = len(record) > _MOST_RECORD or record.endswith(_CUT)
    said = mailbox._sexp(record[:_MOST_RECORD].removesuffix(_CUT), record.index(b"("), cut=is_cut)
    named = {str(name).upper(): value for name, value in zip(said[::2], said[1::2], strict=True)}
    if is_cut and isinstance(envelope := named.get("ENVELOPE"), list):
        if envelope and isinstance(envelope[-1], list):
            # Half an address is that of somebody else.
            envelope[-1][-1:] = []
        envelope += [None] * (10 - len(envelope))
    return named


def _entry(there: str, said: Mapping[str, Any], *, outgoing: bool) -> OwnChange:
    """Of an envelope: date, subject, from, sender, reply-to, to, cc, bcc, in-reply-to and
    message-id. The time is the server's: a sender writes any."""
    _, subject, sender, _, _, to, cc, _, answers, message_id = said["ENVELOPE"]
    came = parsedate_to_datetime(said["INTERNALDATE"])
    thread = mailbox._MESSAGE_ID.search(answers or "") or mailbox._MESSAGE_ID.search(
        message_id or ""
    )
    return OwnChange(
        there=there,
        kind="mail",
        title=_decoded(subject),
        starts_at=came if came.tzinfo is not None else came.replace(tzinfo=dt.UTC),
        outgoing=outgoing,
        thread=thread.group() if thread is not None else None,
        people=tuple(islice(_people((sender, "from"), (to, "to"), (cc, "to")), MOST_PEOPLE)),
    )


def _people(*lists: tuple[Iterable[Sequence[str | None]] | None, Role]) -> Iterator[Participant]:
    left = _MOST_NAMES
    for listed, role in lists:
        for name, _, box, host in listed or ():
            # Without a host it is the name of a group, or its end.
            mail = f"{box}@{host}" if box and host else None
            if name and "=?" in name:
                left -= len(name)
                name = name if left >= 0 else None
            if mail or name:
                yield Participant(mail, _decoded(name) or None, role)


def _decoded(value: str | None) -> str:
    if not isinstance(value, str | None):
        raise TypeError("no text")
    return str(mailbox._decoded_words((value or "")[:_MOST_ENCODED]))
