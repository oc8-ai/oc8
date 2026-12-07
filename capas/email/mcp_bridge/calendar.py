"""The calendar tools, independent of the protocol: the neutral `Event`, the
`CalendarBackend` each protocol implements (CalDAV in `caldav_calendar`),
which backend a login uses, what a time the agent writes means, and free
time.

**Time zones.** A time with an offset is absolute. A time without one is
read in the call's `timeZone`, else the login's `time_zone`, else UTC; a
date alone (`YYYY-MM-DD`) is a whole day. Every time shown is ISO 8601 with
the offset of the login's zone, next to `time_zone`. Daylight saving is
`zoneinfo`'s.

**Privacy.** Free/busy answers with times only: never a title, place,
description, attendee or id of an event.

**Limits.** At most `MAX_EVENTS` (250) events per listing, a range of at
most `MAX_RANGE` (366 days), and an event's description cut at
`MAX_BODY_CHARS` (4,000 characters).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from . import caldav_calendar
from .mailbox import Account, Guard, MailError, time_zone

MAX_EVENTS = 250
DEFAULT_EVENTS = 50
MAX_BODY_CHARS = 4_000
MAX_RANGE = timedelta(days=366)
#: How far a range reaches when only one of its ends is given (as microsoft365).
DEFAULT_SPAN = timedelta(days=7)
#: The longest free/busy `duration_minutes`: two weeks.
MAX_DURATION_MINUTES = 14 * 24 * 60

NO_CALENDAR = (
    "No calendar is set up for this mailbox. Enter the address of the calendar "
    "server in the mailbox's login under CalDAV URL (for example "
    "https://cloud.example.com/remote.php/dav/), then try again."
)
UNEXPANDED = (
    "Some recurring events were not expanded by the calendar server: each is "
    "shown once, at its first occurrence, with recurring: true. Their later "
    "occurrences are not listed, and free/busy does not count them."
)

_DATE_ONLY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO = re.compile(r"[0-9T:+\-.Z ]{4,40}")


@dataclass(frozen=True)
class Attendee:
    #: Lower-cased mail address.
    email: str
    name: str = ""
    #: needs-action, accepted, declined, tentative or delegated.
    status: str = "needs-action"

    def as_result(self) -> dict[str, str]:
        return {"email": self.email, "name": self.name, "status": self.status}


@dataclass(frozen=True)
class Event:
    id: str
    calendar_id: str
    subject: str
    #: A `date` for an all-day event (`end` exclusive), else an aware datetime.
    start: datetime | date
    end: datetime | date
    all_day: bool
    location: str
    body: str
    #: Lower-cased mail address, "" when the event has none.
    organizer: str
    attendees: tuple[Attendee, ...]
    #: The login's own answer when it is invited, else None.
    my_status: str | None
    #: confirmed, tentative or cancelled.
    status: str
    recurring: bool
    #: Shown as free (TRANSP:TRANSPARENT): not busy time.
    transparent: bool = False

    def as_result(self, zone: ZoneInfo) -> dict[str, Any]:
        body, cut = self.body, False
        if len(body) > MAX_BODY_CHARS:
            body, cut = body[:MAX_BODY_CHARS], True
        result: dict[str, Any] = {
            "id": self.id,
            "calendar_id": self.calendar_id,
            "subject": self.subject,
            "start": iso(self.start, zone),
            "end": iso(self.end, zone),
            "all_day": self.all_day,
            "time_zone": zone_name(zone),
            "location": self.location,
            "body": body,
            "organizer": self.organizer,
            "attendees": [a.as_result() for a in self.attendees],
            "my_status": self.my_status,
            "status": self.status,
            "recurring": self.recurring,
        }
        if cut:
            result["body_truncated"] = True
        return result


@dataclass(frozen=True)
class NewEvent:
    subject: str
    start: datetime | date
    end: datetime | date
    #: Lower-cased, without the login's own addresses.
    attendees: tuple[str, ...]
    location: str
    body: str
    calendar_id: str | None


@dataclass(frozen=True)
class EventChange:
    """The full state of an event after an update. `location` and `body`
    are None when the call leaves them as they are."""

    subject: str
    start: datetime | date
    end: datetime | date
    attendees: tuple[str, ...]
    location: str | None
    body: str | None
    comment: str


class CalendarBackend(Protocol):
    def calendars(self) -> list[dict[str, Any]]: ...

    def events(
        self, start: datetime, end: datetime, calendar_id: str | None, text: str, limit: int
    ) -> tuple[list[Event], list[str]]:
        """The events overlapping [start, end), sorted by start, at most
        `limit`, and notes for the agent."""
        ...

    def event(self, event_id: str) -> tuple[Event, str]:
        """One event and its version (an ETag, or a JMAP state)."""
        ...

    def create(self, draft: NewEvent) -> dict[str, Any]: ...

    def update(self, event_id: str, version: str, change: EventChange) -> dict[str, Any]: ...

    def cancel(self, event_id: str, version: str, comment: str) -> dict[str, Any]: ...

    def respond(
        self, event_id: str, version: str, response: str, comment: str
    ) -> dict[str, Any]: ...


def backend_for(account: Account, guard: Guard | None) -> CalendarBackend:
    """The calendar of this login: CalDAV when a CalDAV URL is set (it wins
    over a JMAP server's own calendars). Without one there is no calendar
    yet; JMAP Calendars are added in their own module."""
    if account.caldav_url:
        return caldav_calendar.CalDavCalendar(account, guard)
    raise MailError(NO_CALENDAR)


# --- time -----------------------------------------------------------------------------


def zone_name(zone: tzinfo) -> str:
    return getattr(zone, "key", None) or str(zone)


def login_zone(account: Account, override: str = "") -> ZoneInfo:
    """The call's `timeZone` (an IANA name) when given, else the login's."""
    return ZoneInfo(time_zone(override or account.time_zone))


def iso(value: datetime | date, zone: tzinfo) -> str:
    """A date as `YYYY-MM-DD`; a time as ISO 8601 with its offset in `zone`."""
    if isinstance(value, datetime):
        return value.astimezone(zone).isoformat()
    return value.isoformat()


def parse_time(value: Any, zone: ZoneInfo, what: str = "time") -> datetime | date:
    """A time the agent wrote: with an offset as given; without one, in
    `zone`; a date alone (`YYYY-MM-DD`) as a `date` (all-day)."""
    bad = MailError(
        f"The {what} must be an ISO 8601 date (2026-12-10) or date-time "
        "(2026-12-10T14:00, or with an offset: 2026-12-10T14:00+01:00)."
    )
    text = value.strip() if isinstance(value, str) else ""
    if _DATE_ONLY.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise bad from None
    if not _ISO.fullmatch(text) or not text[:1].isdigit():
        raise bad
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise bad from None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    return parsed


def as_datetime(value: datetime | date, zone: tzinfo) -> datetime:
    """`value` as an aware datetime: a date is its midnight in `zone`."""
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time(), zone)


def time_range(
    start: str, end: str, zone: ZoneInfo, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """The range [start, end) of a listing, filled as microsoft365 fills a
    half-given one: only a start reads the 7 days after it; only an end
    reads from now, or the 7 days before it when it has passed; neither
    reads the coming 7 days. A date alone covers that whole day."""
    now = (now or datetime.now(UTC)).replace(microsecond=0)
    since = _bound(start, zone, "start", end=False) if start else None
    until = _bound(end, zone, "end", end=True) if end else None
    if since is None and until is None:
        since, until = now, now + DEFAULT_SPAN
    elif until is None:
        assert since is not None
        until = since + DEFAULT_SPAN
    elif since is None:
        since = now if until > now else until - DEFAULT_SPAN
    if until <= since:
        raise MailError("The end of the range must be after its start.")
    if until - since > MAX_RANGE:
        raise MailError("A range may span at most 366 days; ask for a shorter one.")
    return since, until


def _bound(value: str, zone: ZoneInfo, what: str, *, end: bool) -> datetime:
    parsed = parse_time(value, zone, what)
    if isinstance(parsed, datetime):
        return parsed
    # A date: its midnight; as an end, the midnight after it (the whole day).
    return as_datetime(parsed + timedelta(days=1) if end else parsed, zone)


def span(event: Event, zone: tzinfo) -> tuple[datetime, datetime]:
    """The event's [start, end) as aware datetimes (all-day in `zone`)."""
    start, end = as_datetime(event.start, zone), as_datetime(event.end, zone)
    return start, max(start, end)


# --- free time ------------------------------------------------------------------------


def free_busy(
    events: Sequence[Event], start: datetime, end: datetime, duration: int | None
) -> dict[str, Any]:
    """The busy blocks in [start, end), merged, from `events`; transparent,
    cancelled and declined events do not count. With `duration` (minutes),
    also the free gaps of at least that long. Times only: nothing of what
    an event is about. Shown in `start`'s zone."""
    zone = start.tzinfo or UTC
    blocks: list[tuple[datetime, datetime]] = []
    for event in events:
        if event.transparent or event.status == "cancelled" or event.my_status == "declined":
            continue
        begin, finish = span(event, zone)
        begin, finish = max(begin, start), min(finish, end)
        if finish > begin:
            blocks.append((begin, finish))
    blocks.sort()
    merged: list[tuple[datetime, datetime]] = []
    for begin, finish in blocks:
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    result: dict[str, Any] = {
        "start": iso(start, zone),
        "end": iso(end, zone),
        "busy": [{"start": iso(b, zone), "end": iso(f, zone)} for b, f in merged],
    }
    if duration:
        need = timedelta(minutes=duration)
        gaps: list[dict[str, str]] = []
        cursor = start
        for begin, finish in [*merged, (end, end)]:
            if begin - cursor >= need:
                gaps.append({"start": iso(cursor, zone), "end": iso(begin, zone)})
            cursor = max(cursor, finish)
        result["free"] = gaps
    return result


# --- the tools' work --------------------------------------------------------------------


def _limit(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_EVENTS
    if isinstance(value, bool) or not isinstance(value, int):
        raise MailError("`limit` must be a number.")
    return max(1, min(value, MAX_EVENTS))


def list_calendars(account: Account, *, guard: Guard | None = None) -> list[dict[str, Any]]:
    return backend_for(account, guard).calendars()


def list_events(
    account: Account,
    *,
    start: str = "",
    end: str = "",
    calendar_id: str = "",
    text: str = "",
    limit: Any = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    backend = backend_for(account, guard)
    zone = login_zone(account)
    since, until = time_range(start, end, zone)
    events, notes = backend.events(since, until, calendar_id or None, text.strip(), _limit(limit))
    return {
        "start": iso(since, zone),
        "end": iso(until, zone),
        "time_zone": zone_name(zone),
        "events": [e.as_result(zone) for e in events],
        "notes": notes,
    }


def get_event(account: Account, event_id: str, *, guard: Guard | None = None) -> dict[str, Any]:
    backend = backend_for(account, guard)
    event, _ = backend.event(event_id)
    return event.as_result(login_zone(account))


def _duration(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MailError("`duration_minutes` must be a whole number of minutes, at least 1.")
    if value > MAX_DURATION_MINUTES:
        raise MailError("`duration_minutes` may be at most two weeks.")
    return value


def check_free_busy(
    account: Account,
    *,
    start: str,
    end: str,
    attendees: Sequence[str] = (),
    duration_minutes: Any = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """When the mailbox's own calendars are busy in [start, end), and with
    `duration_minutes` the free gaps that long. Other people's calendars
    cannot be seen here: they are answered "unknown"."""
    backend = backend_for(account, guard)
    zone = login_zone(account)
    if not start or not end:
        raise MailError("`start` and `end` are required.")
    duration = _duration(duration_minutes)
    since, until = time_range(start, end, zone)
    since, until = since.astimezone(zone), until.astimezone(zone)
    events, notes = backend.events(since, until, None, "", MAX_EVENTS)
    if len(events) >= MAX_EVENTS:
        notes.append(
            f"The range holds more than {MAX_EVENTS} events; busy times after the "
            f"{MAX_EVENTS}th are missing. Ask for a shorter range."
        )
    result = free_busy(events, since, until, duration)
    result["time_zone"] = zone_name(zone)
    own = account.own_addresses
    answers: list[dict[str, str]] = []
    others: list[str] = []
    for address in dict.fromkeys(a.strip().lower() for a in attendees if a.strip()):
        if address in own:
            answers.append({"email": address, "availability": "busy times above"})
        else:
            answers.append({"email": address, "availability": "unknown"})
            others.append(address)
    if others:
        notes.append(
            "The availability of "
            + ", ".join(others)
            + " cannot be seen from this mailbox's calendar server; ask them, or "
            "propose times and let them choose."
        )
    result["attendees"] = answers
    result["notes"] = notes
    return result
