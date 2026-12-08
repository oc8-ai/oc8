"""What both calendar backends share (`caldav_calendar`, `jmap_calendar`):
the messages a write is refused with, the answers and statuses an event is
read with, the server's text as one line, the organizer's name, comparing
times, and ISO 8601 durations. Kept apart from `calendar`, which imports
both backends."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from . import text_clean

READ_ONLY = "That calendar is read-only for this mailbox."
CHANGED = "The event changed meanwhile; read it again and retry."
NOT_AN_EVENT = "That is not an event id from calendar_list_events or calendar_get_event."

#: An attendee's answers an event shows; any other reads as needs-action.
PARTSTAT = {"accepted", "declined", "tentative", "delegated", "needs-action"}
#: An event's statuses; any other reads as confirmed.
STATUS = {"confirmed", "tentative", "cancelled"}
#: The longest one-line text of the server's shown (a title, a place, ...).
ONE_LINE = 500
_NAME_BAD = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029"]')


def one_line(value: Any, limit: int = ONE_LINE) -> str:
    """The server's text as one clean line (`text_clean.line`), cut at `limit`."""
    return text_clean.line(value, limit)


def organizer_name(name: str) -> str:
    """The login's display name as the organizer's: without control
    characters and quotes, at most 200 characters."""
    return _NAME_BAD.sub("", name).strip()[:200]


def same_time(a: datetime | date, b: datetime | date) -> bool:
    """The same instant (aware times) or the same date; a date is never a time."""
    if isinstance(a, datetime) != isinstance(b, datetime):
        return False
    return a == b


_DURATION = re.compile(
    r"([+-])?P(?:([0-9]{1,6})W)?(?:([0-9]{1,6})D)?"
    r"(?:T(?:([0-9]{1,6})H)?(?:([0-9]{1,6})M)?(?:([0-9]{1,6})S)?)?"
)


def parse_duration(value: str) -> timedelta | None:
    """An ISO 8601 / RFC 5545 duration (`PT1H30M`, `P1W`, `-P1D`); None when
    it is not one."""
    match = _DURATION.fullmatch(value.strip().upper())
    if not match or value.strip().upper() in ("P", "PT", "+P", "-P"):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -delta if match.group(1) == "-" else delta
