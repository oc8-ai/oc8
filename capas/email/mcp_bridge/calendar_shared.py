"""What both calendar backends share (`caldav_calendar`, `jmap_calendar`):
the messages a write is refused with, and ISO 8601 durations. Kept apart
from `calendar`, which imports both backends."""

from __future__ import annotations

import re
from datetime import timedelta

READ_ONLY = "That calendar is read-only for this mailbox."
CHANGED = "The event changed meanwhile; read it again and retry."
NOT_AN_EVENT = "That is not an event id from calendar_list_events or calendar_get_event."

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
