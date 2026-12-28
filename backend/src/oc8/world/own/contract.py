"""What a capa hands over of a member's own appointments, mails and chats
(`add_own_feed`).

A feed talks to one kind of login and says what it finds. Core stores it, cuts it,
decides when to ask, and shows it to that member alone.

A feed never hands over a text of a mail, an appointment or a chat, a preview or an
attachment.
It drops them while it reads the answer, before anything else sees it, and puts neither
them nor a subject or an address into a log line. Core names an error by its class only.

Times: `starts_at` and `ends_at` carry their zone, whichever: 09:00 in Berlin and 08:00 in
UTC are the same moment. An all-day appointment is no moment but days, and has the same
days wherever its owner is. Take the dates its system says and hand over
`days(first, after)`, `after` being the day after the last. Never turn the midnight an
all-day appointment begins at into UTC: in Berlin that is the evening before.

A chat (`kind="chat"`) is one entry, whatever is written in it: `starts_at` is the time of
its last message, `title` its topic or "", and its people have the role `with`, without
the member themselves.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from oc8.knowledge.connectors.base import ResyncRequired
from oc8.world.own.store import (
    KEPT_AHEAD,
    KEPT_BACK,
    MOST_PEOPLE,
    Kind,
    OwnChange,
    Participant,
    Role,
)

#: Why a feed is not read. Codes only: what a system said may quote an entry.
OwnProblem = Literal[
    # The member has to do something: it is asked no more until then.
    "login_incomplete",
    "login_refused",
    "no_mailbox",
    "no_service",
    "scope_missing",
    # Tried again by itself.
    "busy",
    "no_answer",
    "not_enabled",
    "unreachable",
]


@dataclass(frozen=True)
class Window:
    """What is kept. A feed need not ask for more; core drops what lies outside."""

    since: dt.datetime
    until: dt.datetime

    @classmethod
    def at(cls, now: dt.datetime) -> Window:
        return cls(now - KEPT_BACK, now + KEPT_AHEAD)


@dataclass(frozen=True)
class OwnLogin:
    """The member's login. One of `provider` and `credential_type` is set."""

    account: str
    provider: str | None = None
    credential_type: str | None = None
    #: Of an OAuth login `access_token`; of another one its values, passwords included.
    fields: Mapping[str, str] = field(default_factory=dict, repr=False)
    #: What an OAuth login was granted, as its provider names it. Empty: not known.
    scopes: tuple[str, ...] = ()


@dataclass(frozen=True)
class OwnGone:
    """No longer there, by its id there."""

    there: str


@dataclass(frozen=True)
class OwnToken:
    """Where to go on from. Stored together with everything that came before it."""

    value: dict[str, Any] = field(repr=False)
    #: Whether the feed got further with it. False where it only notes something for the
    #: next call, such as that a login was refused in doubt: it is stored, and the source
    #: is still taken for stuck. So it is with a token equal to the one before.
    is_progress: bool = True


class LoginRefused(Exception):
    """The system does not take the login: its member has to sign in again."""


class ScopeMissing(Exception):
    """The login does not open this feed. Another sign-in may."""


class NoMailbox(Exception):
    """The account has no mailbox or calendar of its own. Signing in again changes
    nothing; that it has one now is for its member to say."""


class NoSuchService(Exception):
    """The account has no such service at all, such as no Teams. Nothing is missing then,
    so nobody is told; that it has one now is for its member to say."""


class Busy(Exception):
    """The system asks for a pause, of so many seconds if it said."""

    def __init__(self, retry_after_s: float | None = None) -> None:
        super().__init__()
        self.retry_after_s = retry_after_s


class OwnFeed(Protocol):
    def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        """What changed since `token`, and it ends when it is up to date.

        Without a token: everything in the window. Once that has ended, over as many
        calls as it takes, core removes what did not come. So a feed raises if it could
        not read a page or a folder. An entry it cannot read stops nothing: it leaves
        that one out, counts it and goes on. An older copy goes with the next whole
        reading.

        Yield an `OwnToken` after each page and at the end. Core may stop after any of
        them and calls again with it. It has to lead on even in the midst of a first
        reading, and changes made meanwhile must come after it. A feed that yields none
        is read as a whole each time. After 5000 changes without a token, repeated ones
        counted, the feed has failed: none of them is stored. So has one whose token is
        longer than a million characters. One that is no step further says so
        (`is_progress`): a source that gets no further for a day is paused, not counting
        the time its capa is switched off.

        May raise `ResyncRequired` (the token is no longer taken: core begins without
        one), `LoginRefused`, `ScopeMissing`, `NoMailbox`, `NoSuchService` and `Busy`.
        Everything else is tried again later.

        A feed registered with `when_looked_at` is always asked for everything: a token
        leads on within one reading and is dropped at its end. While entries of it are
        stored, a reading that brings none, and `ScopeMissing`, count as an error that
        passes.

        A call is cancelled after a minute. Let `CancelledError` pass: a feed that keeps
        it is left behind, what it says is dropped, and it is not called again in this
        process until it has ended, which the process itself may wait for when it stops.
        Never block the event loop, neither by a call that waits nor by plain computing.
        Nothing in this process can end that, and it holds up every schedule and every
        other system: put it into a thread (`asyncio.to_thread`), in small parts."""
        ...


@dataclass(frozen=True)
class RegisteredFeed:
    feed: OwnFeed
    provider: str | None = None
    credential_type: str | None = None
    needs_scopes: tuple[str, ...] = ()
    reads: Callable[[Mapping[str, Any]], bool] | None = None
    #: Its system may not be asked all the time: it is read once a night and when its
    #: member looks (`own.daily`), each time as a whole.
    when_looked_at: bool = False
    #: A login need not open it. One that does not has it offered, and nobody is told that
    #: something is missing.
    optional: bool = False

    def opened_by(self, scopes: list[str]) -> bool:
        """Providers name a scope with its resource before it, or without. Nothing is
        known of a login that has none: the feed will say."""
        granted = [scope.casefold() for scope in scopes]
        wanted = [scope.casefold() for scope in self.needs_scopes]
        return (
            not wanted
            or not granted
            or any(has == one or has.endswith(f"/{one}") for has in granted for one in wanted)
        )


def days(first: dt.date, after: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """`starts_at` and `ends_at` of an all-day appointment, `after` being the day after
    its last."""
    midnight = dt.time(tzinfo=dt.UTC)
    return dt.datetime.combine(first, midnight), dt.datetime.combine(after, midnight)


__all__ = [
    "MOST_PEOPLE",
    "Busy",
    "Kind",
    "LoginRefused",
    "NoMailbox",
    "NoSuchService",
    "OwnChange",
    "OwnFeed",
    "OwnGone",
    "OwnLogin",
    "OwnProblem",
    "OwnToken",
    "Participant",
    "RegisteredFeed",
    "ResyncRequired",
    "Role",
    "ScopeMissing",
    "Window",
    "days",
]
