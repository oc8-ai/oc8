"""How often a feed is read that may not be asked all the time (`when_looked_at`).

Once a night, and when its member looks. A reading that failed is tried again, but only so
many times until the next night. All of it is kept in the token of the source and noted
before the system is asked, so that no crash, no switching off and on and no other account
behind the login gives a further reading. It holds times and numbers, nothing of an entry."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from typing import Any, Final

#: Its place in the token.
KEY: Final = "daily"
#: How often a reading that failed is tried again until the next night.
MOST_RETRIES: Final = 3
#: As if so many had failed before: with few tries a short outage must not take them all.
WAIT_AS_AFTER: Final = 3
#: Between a reading and the night's that follows it, unless the member asked in between,
#: and between those of two nights. Less than a day, as the clocks change, and as the
#: runner is not always on time.
APART: Final = dt.timedelta(hours=20)
#: The longest a system is left alone when it asks for it.
LONGEST_WAIT: Final = dt.timedelta(hours=24)
#: After a longer wait a reading is a new one of that day, and not a retry.
RETRY_WITHIN: Final = dt.timedelta(hours=6)
#: Who looks again within this time gets what is there.
LOOK_AGAIN: Final = dt.timedelta(minutes=15)


@dataclass(frozen=True)
class Daily:
    #: From when it is read without anybody looking. None: it never was read. Times are
    #: ISO text, as they are stored.
    night_at: str | None = None
    #: Passes since the last night that did not end well, one that is under way included.
    tries: int = 0
    #: A reading has begun and not ended.
    is_open: bool = False
    #: The member looked, switched it on or signed in again.
    asked: bool = False
    #: When the last pass began.
    last: str | None = None
    #: The system wants to be left alone until then.
    wait_until: str | None = None

    @classmethod
    def of(cls, token: dict[str, Any] | None) -> Daily:
        stored = (token or {}).get(KEY) or {}
        known = {one.name for one in fields(cls)}
        return cls(**{name: value for name, value in stored.items() if name in known})

    def in_(self, token: dict[str, Any] | None) -> dict[str, Any]:
        return {**(token or {}), KEY: self.__dict__}

    def turn(
        self, now: dt.datetime, next_night: Callable[[dt.datetime], dt.datetime]
    ) -> tuple[Daily, bool] | None:
        """As it is once a pass has begun, and whether that reads anew. None: it is not
        its turn."""
        if self.wait_until is not None and now < _time(self.wait_until):
            return None
        begun, is_new = self, True
        if self.night_at is None:
            begun = replace(self, night_at=_text(next_night(now + APART)))
        elif now >= _time(self.night_at):
            begun = replace(self, night_at=_text(next_night(now + APART)), tries=0)
        elif not self.asked:
            if not self._may_go_on:
                return None
            is_new = False
        tries = begun.tries + 1
        return replace(begun, tries=tries, is_open=True, asked=False, last=_text(now)), is_new

    @property
    def _may_go_on(self) -> bool:
        return self.is_open and self.tries <= MOST_RETRIES

    def next_at(self, now: dt.datetime) -> dt.datetime:
        """When it is its turn again."""
        at = now
        if self.night_at is not None and not (self.asked or self._may_go_on):
            at = _time(self.night_at)
        return max(at, _time(self.wait_until)) if self.wait_until is not None else at

    def is_due(self, now: dt.datetime, next_at: dt.datetime | None) -> bool:
        """`next_at`: when the source is looked at again."""
        return (next_at is None or next_at <= now) and self.next_at(now) <= now

    def got_further(self) -> Daily:
        """It may always go on, also where all tries were gone: a long list would never
        come to its end."""
        return replace(self, tries=min(max(0, self.tries - 1), MOST_RETRIES))

    def ended(self) -> Daily:
        """The reading, well."""
        return replace(self.got_further(), is_open=False)

    def waits(self, now: dt.datetime, until: dt.datetime) -> Daily:
        is_open = self.is_open
        if until - now > RETRY_WITHIN and self.night_at is not None:
            # Shortly before the night it would be a second reading: the night's will do.
            is_open = is_open and until + APART <= _time(self.night_at)
        return replace(self, wait_until=_text(until), is_open=is_open)

    def asked_again_at(self) -> dt.datetime | None:
        """From when the member may have it read again. None: at any time."""
        return _time(self.last) + LOOK_AGAIN if self.last else None

    def was_just_read(self, now: dt.datetime, read_at: dt.datetime | None) -> bool:
        times = [*([_time(self.last)] if self.last else []), *([read_at] if read_at else [])]
        return any(now - at < LOOK_AGAIN for at in times)


def asked_for(token: dict[str, Any] | None) -> dict[str, Any] | None:
    """The member wants it read now. One that was never read is due anyway, and other
    feeds have nothing of this."""
    if not token or not token.get(KEY):
        return token
    return replace(Daily.of(token), asked=True).in_(token)


def left_of(token: dict[str, Any] | None) -> dict[str, Any] | None:
    """What stays of a token once all that was read is deleted."""
    if not token or not token.get(KEY):
        return None
    return replace(Daily.of(token), is_open=False, asked=False).in_(None)


def _time(stored: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stored)


def _text(at: dt.datetime) -> str:
    return at.astimezone(dt.UTC).isoformat()


__all__ = [
    "KEY",
    "LONGEST_WAIT",
    "LOOK_AGAIN",
    "MOST_RETRIES",
    "WAIT_AS_AFTER",
    "Daily",
    "asked_for",
    "left_of",
]
