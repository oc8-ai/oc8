"""An IMAP server that does what a test says: GreenMail neither hangs, nor answers oddly,
nor gives a folder another UIDVALIDITY."""

from __future__ import annotations

import datetime as dt
import re
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

NOW = dt.datetime(2027, 1, 11, 9, tzinfo=dt.UTC)
#: A command is answered with nothing more, and the connection stays or goes.
HANG, DROP = object(), object()


def quoted(text: str | None) -> bytes:
    if text is None:
        return b"NIL"
    raw = text.encode("utf-8", "surrogateescape")
    if any(char in raw for char in b'\r\n\0"\\') or not raw.isascii():
        return b"{%d}\r\n%s" % (len(raw), raw)
    return b'"%s"' % raw


def people(*addresses: tuple[str | None, str | None, str | None]) -> bytes:
    """Of (name, mailbox, host)."""
    if not addresses:
        return b"NIL"
    listed = (b"(%s NIL %s %s)" % tuple(quoted(part) for part in one) for one in addresses)
    return b"(" + b"".join(listed) + b")"


MAX = ("Max", "max", "kunde.example")
ADA = ("Ada", "ada", "acme.example")


@dataclass
class Mail:
    subject: str | None = "Hello"
    sender: Any = (MAX,)
    to: Any = (ADA,)
    cc: Any = ()
    reply_to: str | None = None
    message_id: str | None = "<m@kunde.example>"
    date: str | None = "Fri, 8 Jan 2027 10:00:00 +0100"
    received: str = "08-Jan-2027 10:00:05 +0100"
    #: In place of what the fields above make.
    envelope: bytes | None = None

    @property
    def when(self) -> dt.datetime:
        try:
            return dt.datetime.strptime(self.received, "%d-%b-%Y %H:%M:%S %z")
        except ValueError:
            return NOW

    def fetched(self, uid: int, what: str) -> bytes:
        said = [b"UID %d" % uid]
        if "INTERNALDATE" in what:
            said.append(b'INTERNALDATE "%s"' % self.received.encode())
        if "ENVELOPE" in what:
            sender = people(*self.sender)
            parts = (
                quoted(self.date),
                quoted(self.subject),
                *(sender, sender, sender),
                people(*self.to),
                people(*self.cc),
                b"NIL",
                quoted(self.reply_to),
                quoted(self.message_id),
            )
            made = self.envelope if self.envelope is not None else b"(" + b" ".join(parts) + b")"
            said.append(b"ENVELOPE " + made)
        return b"(" + b" ".join(said) + b")"


@dataclass
class Folder:
    flags: str = "\\HasNoChildren"
    uidvalidity: int = 7
    mails: dict[int, Mail] = field(default_factory=dict)


class FakeImap:
    def __init__(self, context: ssl.SSLContext) -> None:
        self.context = context
        #: Speaks without encryption, as before a STARTTLS.
        self.is_plain = False
        self.greeting = b"* OK ready"
        #: As EXAMINE says it, whatever there is.
        self.exists: int | None = None
        self.folders = {"INBOX": Folder(), "Sent": Folder("\\HasNoChildren \\Sent")}
        #: Every command that came, without its tag, and how many connections are open.
        self.commands: list[str] = []
        self.logins = 0
        self.open = 0
        #: Answers a command in its place, if it wants to: `HANG`, `DROP`, lines, the last
        #: one the tagged one without its tag, or what makes up the lines before that one.
        self.instead: Callable[[str], Any] = lambda _: None
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = int(self.sock.getsockname()[1])
        threading.Thread(target=self._accept, daemon=True).start()

    def put(self, folder: str = "INBOX", **mails: Mail) -> None:
        """By uid, as `u5=Mail()`."""
        self.folders[folder].mails.update({int(uid[1:]): one for uid, one in mails.items()})

    def asked(self, name: str) -> list[str]:
        return [one for one in self.commands if one.startswith(name)]

    def fields(self, **overrides: str) -> dict[str, str]:
        return {
            "incoming_protocol": "imap",
            "incoming_host": "localhost",
            "incoming_port": str(self.port),
            "incoming_security": "ssl",
            "smtp_host": "localhost",
            "smtp_port": "465",
            "smtp_security": "ssl",
            "username": "ada",
            "password": "geheim-pw",
            "from_address": "ada@acme.example",
            **overrides,
        }

    def close(self) -> None:
        self.sock.close()
        for one in self._sockets:
            one.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with self._lock:
            self.open += 1
        try:
            tls: socket.socket
            with client if self.is_plain else self.context.wrap_socket(client, True) as tls:
                self._sockets.append(tls)
                self._talk(tls, tls.makefile("rb"))
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self.open -= 1

    def _talk(self, tls: socket.socket, lines: Any) -> None:
        if self.instead("greeting") is HANG:
            lines.readline()
            return
        tls.sendall(self.greeting + b"\r\n")
        within = Folder()
        while line := lines.readline():
            tag, _, command = line.strip().partition(b" ")
            said = command.decode()
            self.commands.append(said)
            answer = self.instead(said)
            if answer is HANG:
                lines.readline()
                return
            if answer is DROP:
                return
            if answer is None:
                name, _, rest = said.partition(" ")
                if name == "EXAMINE":
                    within = self.folders.get(rest.strip('"'), within)
                answer = self._answer(name, rest, within)
            if callable(answer):
                # Made up on the fly.
                for part in answer():
                    tls.sendall(part)
                answer = [b"OK done"]
            *untagged, last = answer
            tls.sendall(b"".join(one + b"\r\n" for one in untagged) + tag + b" " + last + b"\r\n")
            if said == "LOGOUT":
                return

    def _answer(self, name: str, rest: str, within: Folder) -> list[bytes]:
        if name == "CAPABILITY":
            return [b"* CAPABILITY IMAP4rev1", b"OK done"]
        if name == "LOGIN":
            self.logins += 1
        if name == "LIST":
            listed = self.folders.items()
            return [*(f'* LIST ({f.flags}) "/" "{n}"'.encode() for n, f in listed), b"OK done"]
        if name == "EXAMINE":
            if rest.strip('"') not in self.folders:
                return [b"NO [NONEXISTENT] no such folder"]
            there = len(within.mails) if self.exists is None else self.exists
            count = b"* %d EXISTS" % there
            return [count, b"* OK [UIDVALIDITY %d] valid" % within.uidvalidity, b"OK done"]
        if name == "UID" and rest.startswith("SEARCH "):
            found = " ".join(str(uid) for uid in self._found(rest.split()[1:], within))
            return [f"* SEARCH {found}".strip().encode(), b"OK done"]
        if name == "UID" and rest.startswith("FETCH "):
            _, wanted, what = rest.split(" ", 2)
            items = [
                b"* %d FETCH %s" % (number, within.mails[uid].fetched(uid, what))
                for number, uid in enumerate(sorted(within.mails), 1)
                if in_set(uid, wanted, max(within.mails))
            ]
            return [*items, b"OK done"]
        return [b"* BYE", b"OK done"] if name == "LOGOUT" else [b"OK done"]

    @staticmethod
    def _found(terms: list[str], within: Folder) -> list[int]:
        uids = sorted(within.mails)
        numbers = {uid: number for number, uid in enumerate(uids, 1)}
        last = max(uids, default=0)
        while terms:
            term = terms.pop(0)
            if term == "SINCE":
                since = dt.datetime.strptime(terms.pop(0), "%d-%b-%Y").date()
                uids = [uid for uid in uids if within.mails[uid].when.date() >= since]
            elif term == "UID":
                wanted = terms.pop(0)
                uids = [uid for uid in uids if in_set(uid, wanted, last)]
            elif re.fullmatch(r"[\d:]+", term):
                uids = [uid for uid in uids if in_set(numbers[uid], term, len(numbers))]
            else:
                assert term == "UNDELETED", term
        return uids


def in_set(number: int, wanted: str, last: int) -> bool:
    """`5:*` names the last one too, whatever its number."""
    for part in wanted.split(","):
        first, _, to = part.partition(":")
        ends = sorted(last if end == "*" else int(end) for end in (first, to or first))
        if ends[0] <= number <= ends[1]:
            return True
    return False
