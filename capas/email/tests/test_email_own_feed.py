"""The feed of a member's own mails (own/) over IMAP, against GreenMail and against a
server that does odd things (`imap_fake.py`)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import sys
import threading
import time
import tracemalloc
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from oc8.capas.contributions import PluginContributions
from oc8.capas.loader import import_entry_point
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoMailbox,
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    Participant,
    ResyncRequired,
    Window,
)

from .imap_fake import ADA, DROP, HANG, MAX, NOW, FakeImap, Folder, Mail

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    for stale in [n for n in sys.modules if n == "own" or n.startswith("own.")]:
        del sys.modules[stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import own.mail as feed  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.usefixtures("allow_loopback")

SECRET = "GEHEIM-4711"


class Reader:
    """Core, as far as a feed knows it."""

    def __init__(self, fields: dict[str, str], now: dt.datetime = NOW) -> None:
        self.login = OwnLogin("ada@acme.example", credential_type="mail_account", fields=fields)
        self.window = Window.at(now)
        self.token: dict[str, Any] | None = None
        self.entries: dict[str, OwnChange] = {}
        self.pages: list[int] = []
        #: Of each token, whether it says that it got further.
        self.further: list[bool] = []

    async def read(self, pages: int | None = None) -> None:
        """Up to date, or until so many tokens came."""
        stream = feed.Mail().changes(self.login, self.token, self.window)
        came = 0
        try:
            async for item in stream:
                assert not isinstance(item, OwnGone)
                if isinstance(item, OwnToken):
                    self.token = json.loads(json.dumps(item.value))
                    self.pages.append(came)
                    self.further.append(item.is_progress)
                    came = 0
                    if len(self.pages) == pages:
                        return
                else:
                    came += 1
                    self.entries[item.there] = item
        finally:
            await stream.aclose()

    @property
    def titles(self) -> list[str]:
        return sorted(one.title for one in self.entries.values())


@pytest.fixture
def imap(web_pki: Any) -> Iterator[FakeImap]:
    server = FakeImap(web_pki.server_context)
    try:
        yield server
        # Whatever a test did: nothing was marked as read, and no text was asked for.
        for command in server.commands:
            assert not command.startswith(("SELECT", "UID STORE", "STORE")), command
            assert not any(word in command for word in ("BODY", "RFC822", "TEXT")), command
    finally:
        server.close()


@pytest.fixture
def reader(imap: FakeImap, web_pki: Any) -> Reader:
    return Reader(imap.fields(ca_certificate=web_pki.ca_pem))


async def _until(true: Any, within_s: float = 5) -> None:
    async with asyncio.timeout(within_s):
        while not true():  # noqa: ASYNC110 - it is another thread that makes it true
            await asyncio.sleep(0.01)


# ------------------------------------------------------------------ a real mail server


@pytest.fixture
def mailbox_there(greenmail: Any, trust_test_certificates: Any) -> Any:
    conn = greenmail.imap()
    # They stay: GreenMail cannot delete one. By names that say nothing to other tests.
    for folder in ("Gone-out", "Put-away"):
        conn.create(folder)
    conn.logout()
    return greenmail


async def test_a_real_mailbox(mailbox_there: Any, make_mail: Any) -> None:
    subjects = {
        "=?utf-8?b?R3LDvMOfZSDwn5iA?=": "Grüße 😀",
        "=?iso-8859-1?q?Sch=F6ne?= =?iso-8859-1?q?_Gr=FC=DFe?=": "Schöne Grüße",
        "=?nowhere?q?a?=": "=?nowhere?q?a?=",
    }
    for number, subject in enumerate(subjects):
        raw = make_mail(message_id=f"<{number}@x>", body=SECRET).replace(
            b"Subject: Hello", b"Subject: " + subject.encode()
        )
        mailbox_there.append(raw)
    came = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).replace(hour=9, microsecond=0)
    mailbox_there.append(
        make_mail(sender="agent@example.com", to="Max <max@kunde.example>"),
        folder="Gone-out",
        came=came,
    )
    reader = Reader(mailbox_there.fields(sent_folder="Gone-out"), dt.datetime.now(dt.UTC))
    await reader.read()
    assert reader.titles == sorted(["Hello", *subjects.values()])
    [sent] = [one for one in reader.entries.values() if one.outgoing]
    assert sent.people == (
        Participant("agent@example.com", None, "from"),
        Participant("max@kunde.example", "Max", "to"),
    )
    assert sent.starts_at == came
    assert SECRET not in repr(reader.entries)
    # Nobody has read them.
    conn = mailbox_there.imap()
    conn.select("INBOX")
    assert len(conn.uid("SEARCH", "UNSEEN")[1][0].split()) == 3
    conn.logout()

    await reader.read()
    assert len(reader.entries) == 4 and sum(reader.pages[2:]) == 0
    mailbox_there.append(make_mail(subject="Later"))
    await reader.read()
    assert "Later" in reader.titles


async def test_what_was_deleted_or_moved_is_not_in_the_next_whole_reading(
    mailbox_there: Any, make_mail: Any
) -> None:
    for name in ("stays", "moved", "deleted", "expunged"):
        mailbox_there.append(make_mail(subject=name))
    conn = mailbox_there.imap()
    conn.select("INBOX")
    _, moved, deleted, expunged = conn.uid("SEARCH", "ALL")[1][0].split()
    conn.uid("COPY", moved, "Put-away")
    for uid in (moved, expunged):
        conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    conn.expunge()
    # Its mail program has not cleared up yet.
    conn.uid("STORE", deleted, "+FLAGS", "(\\Deleted)")
    conn.logout()
    reader = Reader(mailbox_there.fields(sent_folder="Gone-out"), dt.datetime.now(dt.UTC))
    await reader.read()
    assert reader.titles == ["stays"]


# ------------------------------------------------------------------------ what is read


async def test_a_mail(imap: FakeImap, reader: Reader) -> None:
    imap.put(u5=Mail(cc=(("Eva", "eva", "acme.example"),)))
    imap.put(
        "Sent",
        u9=Mail("Re: Hello", (ADA,), (MAX,), reply_to="<m@kunde.example>", message_id="<r@x>"),
    )
    await reader.read()
    came = dt.datetime(2027, 1, 8, 9, 0, 5, tzinfo=dt.UTC)
    got = OwnChange(
        there="INBOX:7:5",
        kind="mail",
        title="Hello",
        starts_at=came,
        thread="<m@kunde.example>",
        people=(
            Participant("max@kunde.example", "Max", "from"),
            Participant("ada@acme.example", "Ada", "to"),
            Participant("eva@acme.example", "Eva", "to"),
        ),
    )
    assert reader.entries["INBOX:7:5"] == got
    sent = reader.entries["Sent:7:9"]
    # The answer is in the thread of what it answers.
    assert sent == replace(
        got, there="Sent:7:9", title="Re: Hello", outgoing=True, people=sent.people
    )
    assert [who.role for who in sent.people] == ["from", "to"]
    assert len(imap.asked("LOGIN")) == 1


async def test_the_mailbox_is_read_in_portions_and_goes_on_where_it_was(
    imap: FakeImap, reader: Reader
) -> None:
    # No two uids follow each other: the longest a command gets.
    imap.put(**{f"u{4_000_000_000 + 2 * n}": Mail(f"m{n}") for n in range(1100)})
    await reader.read(pages=1)
    assert reader.pages == [500]
    await reader.read()
    assert len(reader.entries) == 1100
    assert [size for size in reader.pages if size] == [500, 500, 100]
    assert len(imap.asked("UID FETCH")) == 3
    # Servers take no line of any length (RFC 2683).
    assert max(len(command) for command in imap.commands) < 8000


async def test_only_what_is_new_is_asked_for(imap: FakeImap, reader: Reader) -> None:
    imap.put(u4=Mail("old", received="01-Oct-2026 10:00:00 +0000"), u5=Mail())
    # The first day of the window has begun, only not there.
    imap.put(u6=Mail(received="12-Oct-2026 23:00:00 -1200"))
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:5", "INBOX:7:6"]
    imap.commands.clear()
    await reader.read()
    assert imap.asked("UID FETCH") == []
    imap.put(u8=Mail("new"))
    await reader.read()
    [fetch] = imap.asked("UID FETCH")
    assert fetch.split()[2] == "8" and "INBOX:7:8" in reader.entries


async def test_a_folder_that_was_made_anew(imap: FakeImap, reader: Reader) -> None:
    """Its uids name other mails now. Core begins again, and what was there goes."""
    imap.put(u5=Mail())
    await reader.read()
    imap.folders["INBOX"].uidvalidity = 8
    with pytest.raises(ResyncRequired):
        await reader.read()
    reader.token = None
    reader.entries.clear()
    await reader.read()
    assert list(reader.entries) == ["INBOX:8:5"]


async def test_a_large_mailbox_is_searched_in_parts(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The library takes no answer of more than a million characters."""
    monkeypatch.setattr(feed, "SEARCHED_AT_ONCE", 10)
    imap.put(**{f"u{3 * n}": Mail(f"m{n}") for n in range(1, 26)})
    await reader.read()
    assert len(reader.entries) == 25
    searches = [one for one in imap.asked("UID SEARCH") if "UID 1:*" in one]
    # The last is the one folder that has less.
    assert [one.split()[2] for one in searches[:3]] == ["16:25", "6:15", "1:5"]


@pytest.mark.parametrize(
    ("folders", "named", "read"),
    [
        ({"Post": "\\Sent", "Sent": ""}, "", "Post"),
        ({"Gesendete Elemente": ""}, "", "Gesendete Elemente"),
        ({"Post": "\\Sent", "Mine": ""}, "Mine", "Mine"),
        ({"Post": "\\Sent"}, "Elsewhere", "Post"),
        # The member's own program or the provider keeps them all the same.
        ({"Post": "\\Sent"}, "-", "Post"),
        ({"Other": ""}, "", None),
        ({"Post": "\\Sent \\Noselect"}, "", None),
        ({}, "inbox", None),
        ({"inbox": "\\Sent"}, "", None),
    ],
)
async def test_which_folder_is_the_sent_one(
    imap: FakeImap, reader: Reader, folders: dict[str, str], named: str, read: str | None
) -> None:
    imap.folders = {"INBOX": Folder(), **{name: Folder(f) for name, f in folders.items()}}
    for folder in imap.folders:
        imap.put(folder, u1=Mail())
    reader.login = replace(reader.login, fields={**reader.login.fields, "sent_folder": named})
    await reader.read()
    outgoing = {there: one.outgoing for there, one in reader.entries.items()}
    assert outgoing == {"INBOX:7:1": False, **({f"{read}:7:1": True} if read else {})}


# ------------------------------------------------------------- what a sender can choose


@pytest.mark.parametrize(
    ("subject", "title"),
    [
        (None, ""),
        ("", ""),
        ("NIL", "NIL"),
        ("=?utf-8?q?a?= =?utf-8?q?b?=", "ab"),
        ("=?utf-8?b?w?=", "=?utf-8?b?w?="),
        ("=?x-none?q?a?=", "=?x-none?q?a?="),
        ("=?hex?q?ff?=", "=?hex?q?ff?="),
        ("=?utf-8?q?=ff=00?=", None),
        ('a "b" \\c', 'a "b" \\c'),
        ("a\r\n b\0c", None),
        ("caf\udce9", None),
        (') UID 99 INTERNALDATE "01-Jan-2027 00:00:00 +0000" ENVELOPE (', None),
        ("(" * 5000, None),
        ("x" * 200_000, None),
        ("=?" * 100_000, None),
        ("=?a?q?xx" * 50_000, None),
    ],
)
async def test_any_subject(
    imap: FakeImap, reader: Reader, subject: str | None, title: str | None
) -> None:
    imap.put(u5=Mail(subject), u6=Mail("next"))
    began = time.monotonic()
    await reader.read()
    assert time.monotonic() - began < 3
    assert sorted(reader.entries) == ["INBOX:7:5", "INBOX:7:6"]
    if title is not None:
        assert reader.entries["INBOX:7:5"].title == title


async def test_a_mail_that_says_nothing_of_itself(imap: FakeImap, reader: Reader) -> None:
    imap.put(u5=Mail(None, (), (), message_id=None, date=None))
    await reader.read()
    [one] = reader.entries.values()
    assert (one.title, one.people, one.thread) == ("", (), None)


async def test_any_address(imap: FakeImap, reader: Reader) -> None:
    group = (("", "undisclosed", None), ("In", "in", "group.example"), (None, None, None))
    odd = (
        (None, "", ""),
        ("=?utf-8?q?J=C3=BCrgen?=", "j", "x.example"),
        ("=?a?q?" * 20_000, "a@b", "c d"),
        ("Only a name", None, None),
        ("n\0", "\0", "x" * 5000),
    )
    imap.put(u5=Mail(to=group, cc=odd), u6=Mail(to=[ADA] * 5000))
    await reader.read()
    people = reader.entries["INBOX:7:5"].people
    assert Participant("in@group.example", "In", "to") in people
    assert Participant("j@x.example", "Jürgen", "to") in people
    assert Participant("undisclosed", None, "to") not in people
    assert len(reader.entries["INBOX:7:6"].people) == 200


@pytest.mark.parametrize(
    "date", ["Fri, 31 Dec 9999 23:59:59 -1200", "8 Jan 2027 10:00", "0", "soon", "x" * 9000]
)
async def test_the_time_is_the_servers_and_not_the_senders(
    imap: FakeImap, reader: Reader, date: str
) -> None:
    imap.put(u5=Mail(date=date))
    await reader.read()
    [one] = reader.entries.values()
    assert one.starts_at == dt.datetime(2027, 1, 8, 9, 0, 5, tzinfo=dt.UTC)


async def test_a_time_without_a_zone_is_in_utc(imap: FakeImap, reader: Reader) -> None:
    imap.put(
        u5=Mail(received=" 8-Jan-2027 10:00:05"), u6=Mail(received=" 8-Jan-2027 10:00:05 -0000")
    )
    await reader.read()
    assert {one.starts_at for one in reader.entries.values()} == {
        dt.datetime(2027, 1, 8, 10, 0, 5, tzinfo=dt.UTC)
    }


# ------------------------------------------------------------------ one that is not read


async def test_what_nobody_asked_for(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture
) -> None:
    """A server may say at any time that somebody read a mail, or that one came."""
    imap.put(u5=Mail())

    def instead(command: str) -> list[bytes] | None:
        if not command.startswith("UID FETCH"):
            return None
        flags = [b"* 1 FETCH (FLAGS (\\Seen))", b"* 1 FETCH (UID 5 FLAGS (\\Seen))"]
        said = [
            b"* %d FETCH %s" % (uid, Mail().fetched(uid, "ENVELOPE INTERNALDATE")) for uid in (5, 6)
        ]
        return [flags[0], *said, flags[1], b"* 7 EXISTS", b"OK done"]

    imap.instead = instead
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:5"] and "left out" not in caplog.text


async def test_odd_mails_are_left_out_and_counted(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture
) -> None:
    good = Mail(SECRET)
    imap.put(
        u1=good,
        u2=Mail(SECRET, received="soon"),
        u3=Mail(envelope=b'("a" "%s")' % SECRET.encode()),
        u4=Mail(envelope=b"NIL"),
        u5=Mail(envelope=b'(("%s") NIL (' % SECRET.encode()),
        u6=Mail(received="01-Jan-9999 00:00:00 +0000"),
        u7=good,
        u8=Mail(
            envelope=b"(NIL %s%s NIL NIL NIL NIL NIL NIL NIL NIL)" % (b"(" * 40000, b")" * 40000)
        ),
    )
    with caplog.at_level(logging.DEBUG):
        await reader.read()
    # That one is far away is for core to say.
    assert sorted(reader.entries) == ["INBOX:7:1", "INBOX:7:6", "INBOX:7:7"]
    assert "5 mails" in caplog.text
    for quoted in (SECRET, "kunde.example", "acme.example", "geheim-pw", "localhost"):
        assert quoted not in caplog.text


@pytest.mark.parametrize(
    "how", [lambda _: DROP, lambda _: [b"NO not this one"], lambda _: [b"BAD what"]]
)
async def test_a_mail_the_server_does_not_hand_over_stops_no_other(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture, how: Any
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 41)})

    def instead(command: str) -> Any:
        odd = command.startswith("UID FETCH") and "ENVELOPE" in command
        wanted = command.split()[2] if odd else "0"
        return how(wanted) if _names(wanted, 13) else None

    imap.instead = instead
    await reader.read()
    assert len(reader.entries) == 39 and "INBOX:7:13" not in reader.entries
    assert "1 mails" in caplog.text
    # It is not in the way of what comes next.
    imap.put(u41=Mail())
    await reader.read()
    assert "INBOX:7:41" in reader.entries


def _names(wanted: str, uid: int) -> bool:
    ends = [part.partition(":") for part in wanted.split(",")]
    return any(int(first) <= uid <= int(last or first) for first, _, last in ends)


LONG = "=?utf-8?q?=C3=BC?= " * 100
MANY = {
    "recipients": Mail(to=[ADA] * 100_000),
    # Written so that the server has to send each on its own.
    "recipients in literals": Mail(to=[('A"da', "ada", "acme.example")] * 100_000),
    "a subject": Mail("=?utf-8?q?=C3=BC?= " * 250_000),
    "a subject in a literal": Mail('"' + "=?utf-8?q?=C3=BC?= " * 250_000),
    "names": Mail(to=[(LONG, "ada", "acme.example")] * 5000),
    "names in one": Mail(sender=[('"' + "=?a?q?xx" * 600_000, "ada", "acme.example")]),
    "lists": Mail(envelope=b"(" * 3_000_000),
}


@pytest.mark.parametrize("which", MANY)
async def test_a_mail_made_to_take_long_does_not(
    imap: FakeImap, reader: Reader, which: str
) -> None:
    """Whoever has the address can send one, or some."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 501)})
    imap.put(**{f"u{n}": MANY[which] for n in (7, 120, 260, 400)})
    began = time.monotonic()
    await reader.read()
    assert time.monotonic() - began < 5
    assert len(reader.entries) == 500 and imap.logins == 1
    odd = reader.entries.get("INBOX:7:7")
    if which in ("recipients", "recipients in literals", "names"):
        assert odd is not None and odd.title == "Hello"
        assert (10 if which == "names" else 199) < len(odd.people) <= 200
        assert {who.mail for who in odd.people[1:]} == {"ada@acme.example"}
    if which == "a subject":
        # All in one line, whose end is not read.
        assert odd is not None and odd.title.startswith("üüü") and odd.people == ()
    if which in ("a subject in a literal", "names in one"):
        assert odd is not None and Participant("ada@acme.example", "Ada", "to") in odd.people


MEGA = 1_000_000


def _flood(which: str, size: int) -> Iterator[bytes]:
    """The record of mail 7, or of nobody, of `size` MB."""
    begins = b'* 7 FETCH (UID 7 INTERNALDATE "08-Jan-2027 10:00:05 +0100" ENVELOPE ('
    if which == "one text":
        yield begins + b"NIL {%d}\r\n" % (size * MEGA)
        yield from (b"x" * MEGA for _ in range(size))
        yield b" NIL NIL NIL NIL NIL NIL NIL NIL))\r\n"
    elif which == "one line":
        yield begins + b'NIL "'
        yield from (b"x" * MEGA for _ in range(size))
        yield b'" NIL NIL NIL NIL NIL NIL NIL NIL))\r\n'
    elif which == "many texts":
        yield begins + b'NIL "Hello" ('
        yield from (b"{3}\r\nabc " * (MEGA // 9) for _ in range(size))
        yield b") NIL NIL NIL NIL NIL NIL NIL))\r\n"
    elif which == "many records":
        yield from (b"* 9 FETCH (FLAGS (\\Seen))\r\n" * (MEGA // 27) for _ in range(size))
    else:
        long = b"* 9 FETCH (FLAGS ({50000}\r\n" + b"x" * 50_000 + b"))\r\n"
        yield from (long * 20 for _ in range(size))


@pytest.mark.parametrize(
    ("which", "size"),
    [
        ("one text", 1000),
        ("one line", 1000),
        ("many long records", 1000),
        ("many texts", 10),
        ("many records", 15),
    ],
)
async def test_an_answer_of_any_length_is_not_held(
    imap: FakeImap, reader: Reader, which: str, size: int
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 501)})
    floods = 0

    def instead(command: str) -> Any:
        nonlocal floods
        if not command.startswith("UID FETCH") or floods:
            return None
        floods += 1

        def answer() -> Iterator[bytes]:
            yield from _flood(which, size)
            for uid in range(1, 501):
                if uid != 7 or "records" in which:
                    said = Mail().fetched(uid, "ENVELOPE INTERNALDATE")
                    yield b"* %d FETCH %s\r\n" % (uid, said)

        return answer

    imap.instead = instead
    tracemalloc.start()
    try:
        await reader.read()
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # With the part of the server, which is made up here too.
    assert most < 40 * MEGA
    healthy = {f"INBOX:7:{n}" for n in range(1, 501)} - {"INBOX:7:7"}
    assert healthy <= set(reader.entries)
    # Of one mail the rest is dropped. A server that talks beside it is left.
    assert imap.logins == (2 if "records" in which else 1)


async def test_a_page_of_many_large_mails_comes_in_smaller_portions(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed, "_MOST_KEPT", 500_000)
    imap.put(**{f"u{n}": Mail(to=[ADA] * 500) for n in range(1, 101)})
    await reader.read()
    assert len(reader.entries) == 100 and imap.logins == 3


@pytest.mark.parametrize(
    "step", ["CAPABILITY", "LOGIN", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"]
)
async def test_a_server_that_never_stops_talking_is_left(
    imap: FakeImap, reader: Reader, step: str
) -> None:
    imap.put(u5=Mail())

    def endless() -> Iterator[bytes]:
        while True:
            yield b"* OK more\r\n* 9 FETCH (FLAGS (\\Seen))\r\n" * 1000

    imap.instead = lambda command: endless if command.startswith(step) else None
    tracemalloc.start()
    try:
        async with asyncio.timeout(60):
            if step == "LOGOUT":
                await reader.read()
            else:
                with pytest.raises(Exception) as failed:
                    await reader.read()
                assert not isinstance(failed.value, LoginRefused | ResyncRequired)
                assert reader.token is None
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert most < 40 * MEGA
    await _until(lambda: imap.open == 0)


@pytest.mark.parametrize("is_endless", [False, True])
@pytest.mark.parametrize("security", ["ssl", "starttls"])
async def test_a_server_that_says_the_login_is_done_is_left(
    imap: FakeImap, web_pki: Any, security: str, is_endless: bool
) -> None:
    """After PREAUTH there is no STARTTLS any more, and it is not our login."""
    imap.greeting, imap.is_plain = b"* PREAUTH welcome", security == "starttls"

    def endless() -> Iterator[bytes]:
        while True:
            yield b"* OK more\r\n" * 1000

    said = [b"* CAPABILITY IMAP4rev1 STARTTLS", b"OK done"]
    imap.instead = lambda command: (
        (endless if is_endless else said) if command == "CAPABILITY" else None
    )
    reader = Reader(imap.fields(ca_certificate=web_pki.ca_pem, incoming_security=security))
    tracemalloc.start()
    try:
        async with asyncio.timeout(10):
            # Not LoginRefused: the password is as good as before.
            with pytest.raises(feed.MailboxFailed):
                await reader.read()
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert imap.commands == ["CAPABILITY"] and most < 10 * MEGA
    await _until(lambda: imap.open == 0)


@pytest.mark.parametrize(
    "numbers",
    [
        b"5 " * 3_000_000,
        b" ".join(b"%d" % n for n in range(1, 1_000_001)),
        b" ".join(b"%d" % n for n in range(1, 50_002)),
        b"0",
        b"-5",
        b"4294967296",
    ],
    ids=["one", "a million", "one too many", "0", "-5", "2**32"],
)
async def test_a_search_that_answers_what_cannot_be(
    imap: FakeImap, reader: Reader, numbers: bytes
) -> None:
    imap.put(u5=Mail())
    imap.instead = lambda command: (
        [b"* SEARCH " + numbers, b"OK done"] if command.startswith("UID SEARCH") else None
    )
    tracemalloc.start()
    try:
        with pytest.raises(feed.MailboxFailed):
            await reader.read()
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert most < 40 * MEGA and reader.token is None and not imap.asked("UID FETCH")


async def test_a_part_has_no_more_than_was_asked_for(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed, "SEARCHED_AT_ONCE", 4)
    imap.put(**{f"u{n}": Mail() for n in range(1, 7)})
    # The second part has two.
    imap.instead = lambda command: (
        [b"* SEARCH 1 2 3", b"OK done"] if command.startswith("UID SEARCH 1:2 ") else None
    )
    with pytest.raises(feed.MailboxFailed):
        await reader.read()


async def test_the_highest_uid_there_can_be(imap: FakeImap, reader: Reader) -> None:
    imap.put(**{f"u{2**32 - 1}": Mail()})
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:4294967295"]


@pytest.mark.parametrize("bound", ["_MOST_THERE", "_MOST_FOUND"])
async def test_of_a_mailbox_that_is_too_large_the_newest_are_read(
    imap: FakeImap,
    reader: Reader,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bound: str,
) -> None:
    monkeypatch.setattr(feed, "SEARCHED_AT_ONCE", 4)
    monkeypatch.setattr(feed, bound, 10)
    imap.put(**{f"u{n}": Mail() for n in range(1, 31)})
    await reader.read()
    assert set(reader.entries) == {f"INBOX:7:{n}" for n in range(21, 31)}
    assert len([one for one in imap.asked("UID SEARCH") if "UID 1:*" in one]) == 3
    assert caplog.text.count("only its newest mails") == 1
    # What comes later is read all the same.
    caplog.clear()
    imap.put(u31=Mail())
    await reader.read()
    assert "INBOX:7:31" in reader.entries


async def test_a_server_that_claims_any_number_of_mails(imap: FakeImap, reader: Reader) -> None:
    imap.put(u5=Mail())
    imap.exists = 10**15
    async with asyncio.timeout(20):
        await reader.read()
    assert len(imap.asked("UID SEARCH")) <= 2 * 100


async def test_what_nobody_asked_for_does_not_pile_up(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each time less than what would end the connection."""
    monkeypatch.setattr(feed, "SEARCHED_AT_ONCE", 1)
    imap.put(**{f"u{n}": Mail() for n in range(1, 13)})
    talk = b"* 9 FETCH (FLAGS (\\Seen))\r\n" * 35_000
    imap.instead = lambda command: (
        (lambda: iter([talk, b"* SEARCH 5\r\n"])) if command.startswith("UID SEARCH") else None
    )
    tracemalloc.start()
    try:
        await reader.read()
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert list(reader.entries) == ["INBOX:7:5"] and imap.logins == 1
    assert most < 10 * MEGA


async def test_one_mail_that_makes_the_server_talk_for_ever_is_left_out(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    monkeypatch.setattr(feed, "_MOST_KEPT", 500_000)
    imap.put(**{f"u{n}": Mail() for n in range(1, 101)})

    def endless() -> Iterator[bytes]:
        while True:
            yield b"* OK more\r\n" * 1000

    def instead(command: str) -> Any:
        odd = command.startswith("UID FETCH") and "ENVELOPE" in command
        return endless if odd and _names(command.split()[2], 7) else None

    imap.instead = instead
    await reader.read()
    assert len(reader.entries) == 99 and "1 mails" in caplog.text


@pytest.mark.parametrize(
    ("line", "lost"),
    [
        # That is no literal, as `imaplib` sees it too.
        (b"* 9 FETCH (FLAGS ({20} ))\r\n", set()),
        # Here it takes the beginning of the next mail, until the night. No other is lost.
        (b"* OK [ALERT] room for {20}\r\n", {1}),
        (b"* 9 FETCH (UID 9 ENVELOPE (" + b"x" * 200_000 + b"{20}\r\n", {1}),
    ],
)
async def test_a_line_that_only_looks_like_a_literal(
    imap: FakeImap, reader: Reader, line: bytes, lost: set[int]
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 6)})
    asked = 0

    def instead(command: str) -> Any:
        nonlocal asked
        asked += command.startswith("UID FETCH")
        if not command.startswith("UID FETCH") or asked > 1:
            return None
        said = [
            b"* %d FETCH %s" % (n, Mail().fetched(n, "ENVELOPE INTERNALDATE")) for n in range(1, 6)
        ]
        return lambda: iter([line, *(one + b"\r\n" for one in said)])

    imap.instead = instead
    await reader.read()
    assert set(reader.entries) == {f"INBOX:7:{n}" for n in {1, 2, 3, 4, 5} - lost}
    assert imap.logins == 1


async def test_a_word_like_a_literal_at_the_end_of_an_answer(
    imap: FakeImap, reader: Reader
) -> None:
    imap.put(u5=Mail())
    real = imap._answer
    imap._answer = lambda *args: [*(said := real(*args))[:-1], said[-1] + b" {20}"]  # type: ignore[method-assign]
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:5"] and imap.logins == 1


async def test_a_long_page_ends_when_nobody_waits_for_it(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 101)})
    made, real = 0, feed._entry

    def slow(*args: Any, **kwargs: Any) -> Any:
        nonlocal made
        made += 1
        time.sleep(0.05)
        return real(*args, **kwargs)

    monkeypatch.setattr(feed, "_entry", slow)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await reader.read()
    # The connection is cut at once, and tells nothing of the thread.
    await _until(lambda: not any(t.name.startswith("own-imap") for t in threading.enumerate()))
    assert made < 30


@pytest.mark.parametrize("answer", [DROP, [b"NO [LIMIT] slower"], [b"BAD what"]])
@pytest.mark.parametrize("step", ["EXAMINE", "LIST", "UID SEARCH", "UID FETCH"])
async def test_a_page_that_is_not_read_is_an_error_and_passes_no_mail_over(
    imap: FakeImap, reader: Reader, step: str, answer: Any
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 600)})
    imap.instead = lambda command: answer if command.startswith(step) else None
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert not isinstance(failed.value, LoginRefused | NoMailbox | ResyncRequired)
    assert str(failed.value) in ("", "error", "abort", "MailError", "_Refused")
    assert not reader.entries
    # It does not hammer at it.
    assert imap.logins <= 21
    imap.instead = lambda _: None
    await reader.read()
    assert len(reader.entries) == 599


# ----------------------------------------------------------------- a server that hangs


@pytest.mark.parametrize(
    "step", ["greeting", "LOGIN", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH"]
)
async def test_a_server_that_hangs_is_left(imap: FakeImap, reader: Reader, step: str) -> None:
    """At once, with its connection. One that is not yet signed in gives up by itself."""
    imap.put(u5=Mail())
    imap.instead = lambda command: HANG if command.startswith(step) else None
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.7):
            await reader.read()
    assert time.monotonic() - began < 2
    if step not in ("greeting", "LOGIN"):
        await _until(lambda: imap.open == 0)
    # And its place is free again for others.
    imap.instead = lambda _: None
    async with asyncio.timeout(5):
        await reader.read()
    assert len(reader.entries) == 1


async def test_a_login_that_nobody_waits_for_any_more(imap: FakeImap, reader: Reader) -> None:
    def slow(command: str) -> None:
        if command.startswith("LOGIN"):
            time.sleep(0.6)

    imap.instead = slow
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):
            await reader.read()
    await _until(lambda: "LOGOUT" in imap.commands)
    assert imap.asked("LIST") == []


async def test_a_server_that_does_not_say_goodbye(imap: FakeImap, reader: Reader) -> None:
    imap.put(u5=Mail())
    imap.instead = lambda command: HANG if command == "LOGOUT" else None
    async with asyncio.timeout(5):
        await reader.read()
    assert len(reader.entries) == 1


@pytest.mark.parametrize("answer", [DROP, [b"NO not this one"]])
@pytest.mark.parametrize(
    "odd",
    [{7, 8, 260, 261, 499}, set(range(100, 160)), {1}, {600}, set(range(1, 101))],
    ids=["some", "sixty in a row", "the first", "the last", "a hundred at first"],
)
async def test_mails_that_end_the_connection_never_stop_the_others(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture, odd: set[int], answer: Any
) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 601)})

    def instead(command: str) -> Any:
        if not (command.startswith("UID FETCH") and "ENVELOPE" in command):
            return None
        return answer if any(_names(command.split()[2], one) for one in odd) else None

    imap.instead = instead
    last, logins = 0, 0
    while True:
        try:
            await reader.read()
            break
        except Busy as pause:
            # So many logins for each pass, then a pause. And each gets further.
            assert pause.retry_after_s == 600
            assert imap.logins - logins <= 21 and reader.token is not None
            logins = imap.logins
            assert reader.token["INBOX"]["last_uid"] > last
            last = reader.token["INBOX"]["last_uid"]
    assert set(reader.entries) == {f"INBOX:7:{n}" for n in range(1, 601) if n not in odd}
    said = [one.getMessage() for one in caplog.records if "left out" in one.msg]
    assert sum(int(one.split()[1]) for one in said) == len(odd)


async def test_a_mail_is_found_quickly(imap: FakeImap, reader: Reader) -> None:
    """A login each time it was in the way, and the rest is not asked for one by one."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 501)})
    imap.instead = lambda command: (
        DROP if "ENVELOPE" in command and _names(command.split()[2], 260) else None
    )
    await reader.read()
    assert len(reader.entries) == 499
    assert imap.logins <= 10 and len(imap.asked("UID FETCH")) <= 30


async def test_a_mail_the_server_says_nothing_of_at_all(imap: FakeImap, reader: Reader) -> None:
    """Not even its time. That it says so of another shows that it is the mail."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 41)})
    imap.instead = lambda command: (
        DROP if command.startswith("UID FETCH") and _names(command.split()[2], 13) else None
    )
    await reader.read()
    assert len(reader.entries) == 39


async def test_a_connection_that_is_reset(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which is no error of `imaplib`'s."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 41)})
    real = feed._Reading._fetch

    def fetch(self: Any, uids: Any, what: str) -> Any:
        if 13 in uids and "ENVELOPE" in what:
            raise ConnectionResetError
        return real(self, uids, what)

    monkeypatch.setattr(feed._Reading, "_fetch", fetch)
    await reader.read()
    assert len(reader.entries) == 39


async def test_a_folder_made_anew_while_a_mail_is_looked_for(
    imap: FakeImap, reader: Reader
) -> None:
    """Its uids name other mails: they must not be stored by the old number."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 41)})

    def instead(command: str) -> Any:
        if not command.startswith("UID FETCH") or imap.folders["INBOX"].uidvalidity == 8:
            return None
        imap.folders["INBOX"].uidvalidity = 8
        return DROP

    imap.instead = instead
    with pytest.raises(ResyncRequired):
        await reader.read()
    assert not reader.entries


async def test_a_server_that_does_not_answer_at_all_gives_up_by_itself(
    imap: FakeImap, reader: Reader, core_mailbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core_mailbox, "TIMEOUT_SECONDS", 0.3)
    imap.put(u5=Mail(), u6=Mail())
    imap.instead = lambda command: HANG if command.startswith("UID FETCH") else None
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert str(failed.value) == "TimeoutError"
    # Not once for each half of a page.
    assert len(imap.asked("UID FETCH")) == 1


async def test_whoever_stops_reading_leaves_no_connection(imap: FakeImap, reader: Reader) -> None:
    imap.put(**{f"u{n}": Mail() for n in range(1, 1200)})
    await reader.read(pages=1)
    await _until(lambda: imap.open == 0)
    assert "LOGOUT" in imap.commands


# --------------------------------------------------------------------------- the login


@pytest.mark.parametrize(
    ("said", "error"),
    [
        (b"NO [AUTHENTICATIONFAILED] " + SECRET.encode(), LoginRefused),
        (b"NO [authenticationfailed] no", LoginRefused),
        (b"NO [EXPIRED] no", LoginRefused),
        (b"NO no", None),
        # Its member would sign in again for nothing.
        (b"NO [UNAVAILABLE] " + SECRET.encode(), None),
        (b"NO [LIMIT] too many connections", None),
        (b"NO [inuse] busy", None),
        (DROP, None),
    ],
)
async def test_a_login_that_is_not_taken(
    imap: FakeImap, reader: Reader, said: Any, error: type[Exception] | None
) -> None:
    answer = said if said is DROP else [said]
    imap.instead = lambda command: answer if command.startswith("LOGIN") else None
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert isinstance(failed.value, LoginRefused) == (error is LoginRefused)
    assert SECRET not in str(failed.value) and failed.value.__cause__ is None


async def test_a_login_that_lacks_something(imap: FakeImap, reader: Reader) -> None:
    reader.login = replace(reader.login, fields=imap.fields(password=""))
    with pytest.raises(LoginRefused):
        await reader.read()
    assert imap.commands == []


async def test_a_refusal_that_may_pass_is_one_only_the_second_time(
    imap: FakeImap, reader: Reader
) -> None:
    """Many a server says so of too many connections, or while it has a trouble."""
    imap.put(u5=Mail())
    refused = [b"NO [ALERT] Too many simultaneous connections. (Failure)"]
    breaks = "LOGIN"
    imap.instead = lambda command: refused if breaks and command.startswith(breaks) else None
    with pytest.raises(feed.MailboxFailed):
        await reader.read()
    # Once a pass: core waits between them.
    assert len(imap.asked("LOGIN")) == 1
    # A login that is taken in between begins the count anew, whatever comes after it.
    breaks = "LIST"
    with pytest.raises(feed.MailboxFailed):
        await reader.read()
    breaks = "LOGIN"
    with pytest.raises(feed.MailboxFailed):
        await reader.read()
    with pytest.raises(LoginRefused):
        await reader.read()
    assert len(imap.asked("LOGIN")) == 4
    # And none of that is a step: else it went on for ever.
    assert reader.further == [False] * 4
    # Whoever switches it on again has both again.
    with pytest.raises(feed.MailboxFailed):
        await reader.read()
    breaks = ""
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:5"] and set(reader.token or {}) == {"INBOX", "Sent"}
    assert reader.further[-2:] == [True, True]


async def test_a_refusal_in_the_midst_of_a_pass_is_not_of_the_password(
    imap: FakeImap, reader: Reader
) -> None:
    """The same one was taken a moment ago."""
    imap.put(**{f"u{n}": Mail() for n in range(1, 41)})
    asked = 0

    def instead(command: str) -> Any:
        nonlocal asked
        if command.startswith("LOGIN"):
            asked += 1
            return None if asked % 2 else [b"NO too many"]
        return DROP if command.startswith("UID FETCH") else None

    imap.instead = instead
    for _ in range(3):
        with pytest.raises(feed.MailboxFailed):
            await reader.read()
    assert asked == 6


def _opens_sent(command: str) -> bool:
    return command.startswith("EXAMINE") and "Sent" in command


@pytest.mark.parametrize("said", [b"NO [NOPERM] no", b"NO no", b"NO [NONEXISTENT] no"])
async def test_a_sent_folder_that_may_not_be_opened(
    imap: FakeImap, reader: Reader, caplog: pytest.LogCaptureFixture, said: bytes
) -> None:
    imap.put(u5=Mail())
    imap.put("Sent", u1=Mail("mine"))
    imap.instead = lambda command: [said] if _opens_sent(command) else None
    await reader.read()
    assert list(reader.entries) == ["INBOX:7:5"]
    [line] = [one.getMessage() for one in caplog.records if "opened" in one.msg]
    assert "Sent" not in line
    imap.put(u6=Mail())
    await reader.read()
    assert "INBOX:7:6" in reader.entries and sum(map(_opens_sent, imap.commands)) == 1
    # The next reading as a whole.
    imap.instead, reader.token = lambda _: None, None
    await reader.read()
    assert "Sent:7:1" in reader.entries


@pytest.mark.parametrize("answer", [DROP, [b"NO [UNAVAILABLE] later"], [b"BAD what"]])
async def test_a_sent_folder_that_cannot_be_opened_now(
    imap: FakeImap, reader: Reader, answer: Any
) -> None:
    """Its mails would be taken for gone."""
    imap.put("Sent", u1=Mail("mine"))
    imap.instead = lambda command: answer if _opens_sent(command) else None
    with pytest.raises(feed.MailboxFailed):
        await reader.read()
    imap.instead = lambda _: None
    await reader.read()
    assert reader.titles == ["mine"]


async def test_an_account_without_a_mailbox(imap: FakeImap, reader: Reader) -> None:
    del imap.folders["INBOX"]
    with pytest.raises(NoMailbox):
        await reader.read()


async def test_it_goes_only_where_core_lets_a_login_go(
    imap: FakeImap, reader: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "outbound_allowed_private", "")
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert imap.open == 0 and imap.commands == []
    assert "localhost" not in str(failed.value)


async def test_core_knows_the_feed() -> None:
    before = {name for name in sys.modules if name.partition(".")[0] in ("events", "mcp_bridge")}
    contrib = PluginContributions("email")
    import_entry_point(str(PLUGIN_ROOT), "own:register")(contrib)  # type: ignore[operator]
    after = {name for name in sys.modules if name.partition(".")[0] in ("events", "mcp_bridge")}
    assert after == before
    assert set(contrib.own_feeds) == {"mail"}
    [own] = contrib.own_feeds.values()
    assert (own.provider, own.credential_type) == (None, "mail_account")
    assert own.reads is not None
    # One from before there was a choice has none stored.
    read = {
        value: own.reads({"incoming_protocol": value}) for value in ("imap", "", "pop3", "jmap")
    }
    assert read == {"imap": True, "": True, "pop3": False, "jmap": False}
    assert own.reads({}) and own.reads({"incoming_protocol": " IMAP "})
