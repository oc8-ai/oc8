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
from contextlib import suppress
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
#: Of one reading, to get round mails that a server does not hand over.
_RECONNECTS: Final = 20
_GOODBYE_S: Final = 1.0
#: A sender chooses how much a mail says of itself, and some such mails must neither fill
#: the memory nor stop the feed. So of each only so many bytes are looked at, and of one
#: text in it.
_MOST_RECORD: Final = 100_000
#: Of one answer. Two hundred of 500 healthy mails may each say 50,000 bytes.
_MOST_ANSWER = 10_000_000
#: Answers of a reading that are full without a single mail that was asked for.
_USELESS: Final = 10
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
        self._useless = 0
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
            session.__exit__(None, None, None)

    def _folders(self) -> list[str]:
        """The inbox, and the sent folder if there is one."""
        folders = mailbox._folders(self._conn)
        known = [(one["name"], one["special_use"], None) for one in folders]
        # "-" keeps no copy of what an agent sends, and names no folder.
        chosen = mailbox.listed_folder(known, self._account.sent_folder)
        sent = chosen[0] if chosen is not None else mailbox.sent_folder_of(folders)
        sent = mailbox.canonical_folder(sent or "")
        return ["INBOX", *([sent] if sent not in ("", "INBOX") else [])]

    def _examine(self, folder: str) -> tuple[int, int]:
        """Its UIDVALIDITY, and how many mails it has."""
        typ, said = self._conn.select(mailbox._folder_arg(folder), readonly=True)
        if typ != "OK":
            if folder == "INBOX" and b"[NONEXISTENT]" in (said[0] or b"").upper():
                raise NoMailbox
            raise _Refused
        _, uidvalidity = self._conn.response("UIDVALIDITY")
        return int(uidvalidity[0]), int(said[0] or 0)

    def _new(self, there: int, last: int) -> list[int]:
        # The server goes by days, in its own zone.
        since = (self._window.since - dt.timedelta(days=1)).date().isoformat()
        which = f"UID {last + 1}:* UNDELETED SINCE {mailbox._imap_date(since)}"
        found: set[int] = set()
        # From the end: a mail that is deleted meanwhile moves the later ones forward.
        for to in range(there, 0, -SEARCHED_AT_ONCE):
            part = f"{max(to - SEARCHED_AT_ONCE, 0) + 1}:{to} " if there > SEARCHED_AT_ONCE else ""
            typ, data = self._conn.uid("SEARCH", part + which)
            if typ != "OK":
                raise _Refused
            found.update(int(uid) for uid in b" ".join(one or b"" for one in data).split())
        return sorted(uid for uid in found if uid > last)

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
            records, is_full = self._fetch(uids, _ABOUT)
            if is_full:
                yield from self._rest(uids, records, uidvalidity)
            else:
                yield from records
            return
        except _Refused:
            pass
        except imaplib.IMAP4.error:
            self._reconnect(uidvalidity)
        if len(uids) == 1:
            # If it is silent about anything else too, it is not the mail.
            self._fetch(uids, "(UID INTERNALDATE)")
            yield None
            return
        half = len(uids) // 2
        yield from self._fetched(uids[:half], uidvalidity)
        yield from self._fetched(uids[half:], uidvalidity)

    def _rest(
        self, uids: Sequence[int], records: list[bytes], uidvalidity: int
    ) -> Iterator[bytes | None]:
        """What came of an answer that was too much at once, and then the others."""
        left = set(uids)
        while records:
            record = records.pop(0)
            with suppress(IndexError, KeyError, TypeError, ValueError):
                left.discard(int(_said(record)["UID"]))
            yield record
        if len(left) == len(uids):
            self._useless += 1
            if self._useless > _USELESS:
                raise MailboxFailed
            if len(uids) == 1:
                yield None
                return
        others = sorted(left)
        half = (len(others) + 1) // 2
        for some in (others[:half], others[half:]):
            if some:
                yield from self._fetched(some, uidvalidity)

    def _reconnect(self, uidvalidity: int) -> None:
        self._close()
        self._reconnects += 1
        if self._reconnects > _RECONNECTS:
            raise MailboxFailed
        self._open()
        if self._examine(self._folder)[0] != uidvalidity:
            raise ResyncRequired

    def _fetch(self, uids: Sequence[int], what: str) -> tuple[list[bytes], bool]:
        """An answer for each mail, up to a little more than `_MOST_RECORD`, and whether
        there were more. `imaplib` cuts each up at its literals, and what comes after the
        last one is no pair."""
        conn = self._conn
        answer = _Answer(conn.file)
        conn.read, conn.readline = answer.read, answer.readline
        try:
            typ, data = conn.uid("FETCH", _ranges(uids), what)
        finally:
            del conn.read, conn.readline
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
        return records, answer.is_full


class _Answer:
    """Reads one FETCH in place of `IMAP4.read` and `IMAP4.readline`, which hold whatever
    comes and give up over a long line. Counted while reading: past `_MOST_RECORD` of one
    record its rest is dropped, past `_MOST_ANSWER` every further record. The end of the
    answer is found all the same, so the connection stays good."""

    def __init__(self, file: Any) -> None:
        self._file = file
        self._record = self._whole = 0
        self._goes_on = False
        #: Something was left out that may come if less is asked for at once.
        self.is_full = False

    def read(self, size: int) -> bytes:
        kept: bytes = self._file.read(min(size, _MOST_TEXT))
        self._drop(size - len(kept))
        self._count(len(kept))
        return kept

    def readline(self) -> bytes:
        if not self._goes_on:
            self._record = 0
        while True:
            line, literal = self._line()
            is_new = not self._goes_on
            self._goes_on = literal is not None
            if is_new and self._whole > _MOST_ANSWER and line.startswith(b"* "):
                self.is_full = True
                self._drop_record(literal)
                continue
            self._count(len(line))
            # Beside what it holds, each piece takes some room of its own.
            self._whole += 200
            # Some more, so that what is made of the pieces is surely longer than that.
            if literal is not None and self._record > _MOST_RECORD + 500:
                self._drop_record(literal)
                return line[: line.rindex(b"{")] + b"\r\n"
            return line

    def _count(self, size: int) -> None:
        self._record += size
        self._whole += size

    def _drop_record(self, literal: int | None) -> None:
        while literal is not None:
            self._drop(literal)
            _, literal = self._line()
        self._goes_on = False

    def _drop(self, size: int) -> None:
        while size > 0:
            dropped = len(self._file.read(min(size, 65536)))
            if not dropped:
                raise imaplib.IMAP4.abort
            size -= dropped

    def _line(self) -> tuple[bytes, int | None]:
        """Its beginning and its end, which says how long a literal after it is."""
        line: bytes = self._file.readline(_MOST_RECORD + 1)
        end = line
        while end and not end.endswith(b"\n"):
            end = end[-32:] + self._file.readline(65536)
            if len(end) <= 32:
                raise imaplib.IMAP4.abort
        found = _LITERAL_NEXT.search(end)
        return line if end is line else line + end[-32:], int(found[1]) if found else None


_LITERAL_NEXT: Final = re.compile(rb"\{(\d+)\}\r\n$")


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
    is_cut = len(record) > _MOST_RECORD
    said = mailbox._sexp(record[:_MOST_RECORD], record.index(b"("), cut=is_cut)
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
