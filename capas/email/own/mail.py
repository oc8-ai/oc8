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
import socket
from collections.abc import AsyncIterator, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final

from oc8.world.own.contract import (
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
#: A sender chooses how long a subject is, and decoding takes the square of it. Core keeps
#: 500 characters, which encoded are fewer than these.
_MOST_ENCODED: Final = 4000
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
        records, odd = self._fetched(uids, uidvalidity) if uids else ([], 0)
        for record in records:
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

    def _fetched(self, uids: Sequence[int], uidvalidity: int) -> tuple[list[bytes], int]:
        """What the server says of these, and how many it does not hand over: one that is
        too much for it, or for `imaplib`, must not stop all the others."""
        try:
            return self._fetch(uids, _ABOUT), 0
        except _Refused:
            pass
        except imaplib.IMAP4.error:
            self._reconnect(uidvalidity)
        if len(uids) == 1:
            # If it is silent about anything else too, it is not the mail.
            self._fetch(uids, "(UID INTERNALDATE)")
            return [], 1
        half = len(uids) // 2
        first, odd = self._fetched(uids[:half], uidvalidity)
        second, more = self._fetched(uids[half:], uidvalidity)
        return first + second, odd + more

    def _reconnect(self, uidvalidity: int) -> None:
        self._close()
        self._reconnects += 1
        if self._reconnects > _RECONNECTS:
            raise MailboxFailed
        self._open()
        if self._examine(self._folder)[0] != uidvalidity:
            raise ResyncRequired

    def _fetch(self, uids: Sequence[int], what: str) -> list[bytes]:
        """An answer for each mail. `imaplib` cuts it up at its literals, and what comes
        after the last one is no pair."""
        typ, data = self._conn.uid("FETCH", _ranges(uids), what)
        if typ != "OK":
            raise _Refused
        records, parts = [], []
        for item in data:
            if isinstance(item, tuple):
                parts += [item[0], b"\r\n", item[1]]
            elif item is not None:
                records.append(b"".join([*parts, item]))
                parts = []
        return records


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
    said = mailbox._sexp(record, record.index(b"("))
    return {str(name).upper(): value for name, value in zip(said[::2], said[1::2], strict=True)}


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
        people=(*_people(sender, "from"), *_people(to, "to"), *_people(cc, "to")),
    )


def _people(listed: Iterable[Sequence[str | None]] | None, role: Role) -> Iterator[Participant]:
    for name, _, box, host in listed or ():
        # Without a host it is the name of a group, or its end.
        mail = f"{box}@{host}" if box and host else None
        if mail or name:
            yield Participant(mail, _decoded(name) or None, role)


def _decoded(value: str | None) -> str:
    return str(mailbox._decoded_words((value or "")[:_MOST_ENCODED]))
