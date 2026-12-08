"""The calendar tools, independent of the protocol: the neutral `Event`, the
`CalendarBackend` each protocol implements (CalDAV in `caldav_calendar`,
JMAP Calendars in `jmap_calendar`),
which backend a login uses, what a time the agent writes means, and free
time.

**Time zones.** A time with an offset is absolute. A time without one is
read in the call's `timeZone`, else the login's `time_zone`, else UTC; a
date alone (`YYYY-MM-DD`) is a whole day. Every time shown is ISO 8601 with
the offset of the login's zone, next to `time_zone`. Daylight saving is
`zoneinfo`'s.

**Privacy.** Free/busy answers with times only: never a title, place,
description, attendee or id of an event, also for other people whose
availability the server shares.

**Limits.** At most `MAX_EVENTS` (250) events per listing, a range of at
most `MAX_RANGE` (366 days), and an event's description cut at
`MAX_BODY_CHARS` (4,000 characters).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from . import caldav_calendar, jmap_calendar
from .mailbox import _ADDRESS, Account, Guard, MailError, time_zone

MAX_EVENTS = 250
#: The most attendees one event shows; the rest are counted.
MAX_ATTENDEES_SHOWN = 200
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

_MORE = " more event(s) in this range are not shown"


def more_note(count: int) -> str:
    """The note of a listing cut at its limit, `count` events short."""
    return f"{count}{_MORE}; narrow the range or the text."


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
    #: Attendees that are not mail addresses (rooms, `urn:uuid:` resources),
    #: shown read-only: over CalDAV as `name <address>` (the address alone
    #: when unnamed), over JMAP by their name.
    resources: tuple[str, ...] = ()
    #: Attendees not shown: beyond `MAX_ATTENDEES_SHOWN`, with an unclear
    #: address, or (JMAP) two participants with one address. CalDAV merges
    #: an address listed twice into one attendee instead.
    hidden_attendees: int = 0
    #: The organizer is given as a `mailto:` address that is not a plain mail
    #: address (hidden or control characters, say): `organizer` is then "",
    #: and every write is refused.
    organizer_unclear: bool = False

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
            "resources": list(self.resources),
            "my_status": self.my_status,
            "status": self.status,
            "recurring": self.recurring,
        }
        if cut:
            result["body_truncated"] = True
        if self.hidden_attendees:
            result["more_attendees"] = self.hidden_attendees
        if self.organizer_unclear:
            result["organizer_unclear"] = True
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
    def own_addresses(self) -> set[str]:
        """Every address that is this mailbox on the calendar server (its
        calendar addresses and the login's own), lower-cased."""
        ...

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

    def availability(
        self, addresses: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, datetime]]]:
        """The busy times of other people, by address, for those the server
        shares them for; the others are left out."""
        ...


def backend_for(account: Account, guard: Guard | None) -> CalendarBackend:
    """The calendar of this login: CalDAV when a CalDAV URL is set (the
    person typed it, so it wins over a JMAP server's own calendars), else
    JMAP Calendars when the login's JMAP server offers them, else none."""
    if account.caldav_url:
        return caldav_calendar.CalDavCalendar(account, guard)
    if account.incoming_protocol == "jmap":
        backend = jmap_calendar.for_account(account, guard)
        if backend is not None:
            return backend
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


def merge_busy(
    blocks: Sequence[tuple[datetime, datetime]], start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """`blocks` clipped to [start, end), sorted, and merged where they touch."""
    clipped = sorted(
        (max(begin, start), min(finish, end))
        for begin, finish in blocks
        if min(finish, end) > max(begin, start)
    )
    merged: list[tuple[datetime, datetime]] = []
    for begin, finish in clipped:
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged


def free_busy(
    events: Sequence[Event], start: datetime, end: datetime, duration: int | None
) -> dict[str, Any]:
    """The busy blocks in [start, end), merged, from `events`; transparent,
    cancelled and declined events do not count. With `duration` (minutes),
    also the free gaps of at least that long. Times only: nothing of what
    an event is about. Shown in `start`'s zone."""
    zone = start.tzinfo or UTC
    merged = merge_busy(
        [
            span(event, zone)
            for event in events
            if not (
                event.transparent or event.status == "cancelled" or event.my_status == "declined"
            )
        ],
        start,
        end,
    )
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
    text = _written(text, "text", MAX_TEXT_CHARS).strip()
    backend = backend_for(account, guard)
    zone = login_zone(account)
    since, until = time_range(start, end, zone)
    events, notes = backend.events(since, until, calendar_id or None, text, _limit(limit))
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
    `duration_minutes` the free gaps that long. Other people's busy times
    are shown when the calendar server shares them (JMAP's
    `principals:availability`); otherwise they are answered "unknown"."""
    if not start or not end:
        raise MailError("`start` and `end` are required.")
    asked = list(addresses([a for a in attendees if isinstance(a, str) and a.strip()], set()))
    backend = backend_for(account, guard)
    zone = login_zone(account)
    duration = _duration(duration_minutes)
    since, until = time_range(start, end, zone)
    since, until = since.astimezone(zone), until.astimezone(zone)
    events, notes = backend.events(since, until, None, "", MAX_EVENTS)
    if any(_MORE in n for n in notes):
        notes = [n for n in notes if _MORE not in n]
        notes.append(
            f"The range holds more than {MAX_EVENTS} events; busy times after the "
            f"{MAX_EVENTS}th are missing. Ask for a shorter range."
        )
    result = free_busy(events, since, until, duration)
    result["time_zone"] = zone_name(zone)
    own = backend.own_addresses()
    looked_up = [a for a in asked if a not in own][:MAX_ATTENDEES]
    shared = backend.availability(looked_up, since, until) if looked_up else {}
    answers: list[dict[str, Any]] = []
    others: list[str] = []
    for address in asked:
        if address in own:
            answers.append({"email": address, "availability": "busy times above"})
        elif address in shared:
            busy = merge_busy(shared[address], since, until)
            answers.append(
                {
                    "email": address,
                    "availability": "busy times listed",
                    "busy": [{"start": iso(b, zone), "end": iso(f, zone)} for b, f in busy],
                }
            )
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


# --- writing ----------------------------------------------------------------------------

#: The most attendees one event may invite.
MAX_ATTENDEES = 50
MAX_SUBJECT_CHARS = 1_000
MAX_LOCATION_CHARS = 1_000
MAX_WRITE_BODY_CHARS = 20_000
MAX_COMMENT_CHARS = 1_000
#: The longest text a listing searches for.
MAX_TEXT_CHARS = 500
RESPONSES = {"accept": "ACCEPTED", "decline": "DECLINED", "tentative": "TENTATIVE"}
RECURRING = (
    "This is a recurring event (or one of its occurrences). Changing or "
    "cancelling recurring events is not supported here, so a wrong edit cannot "
    "move or cancel a whole series: change it in your calendar app."
)
UNCLEAR_ORGANIZER = (
    "The organizer address of this event cannot be read, so it cannot be shown "
    "for approval; handle this event in your calendar app."
)
NOT_ORGANIZER = (
    "You are not the organizer of this event, so you cannot change or cancel it; "
    "answer it with calendar_respond_to_invite instead."
)
_ADDRESS_BAD = re.compile(r'[\x00-\x20\x7f-\x9f\u2028\u2029"<>]')


def _written(value: str, what: str, limit: int, *, required: bool = False) -> str:
    text = value if isinstance(value, str) else ""
    if required and not text.strip():
        raise MailError(f"`{what}` is required.")
    if len(text) > limit:
        raise MailError(f"`{what}` may be at most {limit:,} characters.")
    return text


def addresses(values: Sequence[str], own: set[str]) -> tuple[str, ...]:
    """The attendees to write: valid mail addresses, lower-cased, each once,
    without the login's own; at most `MAX_ATTENDEES`."""
    out: list[str] = []
    for value in values:
        address = value.strip().lower() if isinstance(value, str) else ""
        if _ADDRESS_BAD.search(address) or not _ADDRESS.fullmatch(address):
            raise MailError(f"An attendee is not a valid email address: {value!r:.80}.")
        if address not in own and address not in out:
            out.append(address)
    if len(out) > MAX_ATTENDEES:
        raise MailError(f"An event may have at most {MAX_ATTENDEES} attendees.")
    return tuple(out)


def event_times(start: str, end: str, zone: ZoneInfo) -> tuple[datetime | date, datetime | date]:
    """The start and end of an event to write: both dates (all-day, `end`
    exclusive) or both date-times, `end` after `start`."""
    since = parse_time(start, zone, "start")
    until = parse_time(end, zone, "end")
    if isinstance(since, datetime) != isinstance(until, datetime):
        raise MailError(
            "`start` and `end` must both be dates (an all-day event) or both date-times."
        )
    if as_datetime(until, zone) <= as_datetime(since, zone):
        raise MailError("The end of an event must be after its start.")
    return since, until


def _same_start(event: Event, wanted: datetime | date) -> bool:
    if isinstance(event.start, datetime) and isinstance(wanted, datetime):
        return event.start == wanted
    if not isinstance(event.start, datetime) and not isinstance(wanted, datetime):
        return event.start == wanted
    return False


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


_NAMED = re.compile(r"(.*) <([^<>]*)>")


def _resource_key(text: str) -> str:
    """What binds a room or resource: as shown, spacing aside but not case
    (the approval card shows it exactly). A CalDAV room is shown as
    `name <address>` and bound by its address only, so a renamed room is the
    same room. A JMAP room has no address that is shown and is bound by its
    name (its label): two rooms of one name are counted, not told apart."""
    spaced = " ".join(text.split())
    named = _NAMED.fullmatch(spaced)
    return named.group(2).strip() if named else spaced


def _same_resources(event: Event, given: Sequence[str]) -> bool:
    """Whether `given` names exactly the event's rooms and resources, each
    as often as the event has it (`_resource_key`)."""
    named = sorted(_resource_key(r) for r in given if isinstance(r, str))
    return named == sorted(_resource_key(r) for r in event.resources)


def check_binding(
    event: Event,
    own: set[str],
    zone: ZoneInfo,
    *,
    subject: str,
    start: str,
    attendees: Sequence[str] | None = None,
    organizer: str | None = None,
    resources: Sequence[str] | None = None,
) -> None:
    """Refuse unless the event on the server is the one that was approved:
    the same title (spacing and case aside), the same start instant, the
    same attendees (the organizer and this mailbox aside), for a change the
    same rooms and resources and, for an answer, the same organizer. The
    refusal names the server's values, so a new call (and its approval) can
    show them."""
    differs: list[str] = []
    if _norm(subject) != _norm(event.subject):
        differs.append("subject")
    if not _same_start(event, parse_time(start, zone, "start")):
        differs.append("start")
    skip = own | {event.organizer} | {a.email for a in event.attendees if a.email in own}
    current = {a.email for a in event.attendees} - skip
    if attendees is not None:
        given = {a.strip().lower() for a in attendees if isinstance(a, str)} - skip
        if given != current:
            differs.append("attendees")
    if resources is not None and not _same_resources(event, resources):
        differs.append("resources")
    if organizer is not None and organizer.strip().lower() != event.organizer:
        differs.append("organizer")
    if not differs:
        return
    shown = event.as_result(zone)
    values = [f'subject "{event.subject}"', f"start {shown['start']}"]
    if attendees is not None:
        values.append("attendees [" + ", ".join(sorted(current)) + "]")
    if resources is not None:
        values.append("resources " + json.dumps(list(event.resources), ensure_ascii=False))
    if organizer is not None:
        values.append(f"organizer {event.organizer or '(none)'}")
    raise MailError(
        "This event does not match what was approved ("
        + ", ".join(differs)
        + " differ). On the calendar it has "
        + "; ".join(values)
        + ". Call again with these values, so that the approval shows them."
    )


def _refuse_recurring(event: Event | None, event_id: str) -> None:
    if "#" in event_id or (event is not None and event.recurring):
        raise MailError(RECURRING)


def _invitees(backend: CalendarBackend, account: Account, values: Sequence[str]) -> tuple[str, ...]:
    """`addresses()` checked before any request, then without every address
    the server knows as this mailbox."""
    checked = addresses(values, account.own_addresses)
    if not checked:
        return checked
    own = backend.own_addresses()
    return tuple(a for a in checked if a not in own)


def _refuse_unclear_organizer(event: Event) -> None:
    if event.organizer_unclear:
        raise MailError(UNCLEAR_ORGANIZER)


def _require_organizer(event: Event, own: set[str]) -> None:
    _refuse_unclear_organizer(event)
    if event.organizer and event.organizer not in own:
        raise MailError(NOT_ORGANIZER)


def _refuse_hidden(event: Event, what: str) -> None:
    if event.hidden_attendees:
        raise MailError(
            "This event has attendees that cannot be shown for approval (more than "
            f"{MAX_ATTENDEES_SHOWN}, with an unclear address, or two participants with one "
            f"address); {what} it in your calendar app."
        )


def _check_removed(event: Event, own: set[str], change: EventChange, named: Sequence[str]) -> None:
    """Refuse unless `named` (the call's `remove_attendees`) is exactly who
    the update drops, so the approval shows everyone it changes."""
    skip = own | {event.organizer}
    current = sorted({a.email for a in event.attendees} - skip)
    removed = set(current) - set(change.attendees)
    given = {a.strip().lower() for a in named if isinstance(a, str)} - skip
    if given == removed:
        return
    raise MailError(
        "`remove_attendees` must name exactly the attendees this update removes ("
        + (", ".join(sorted(removed)) or "none")
        + "). The event's attendees are now: "
        + (", ".join(current) or "none")
        + ". Call again with these values, so that the approval shows them."
    )


def create_event(
    account: Account,
    *,
    subject: str,
    start: str,
    end: str,
    attendees: Sequence[str] = (),
    location: str = "",
    body: str = "",
    calendar_id: str = "",
    time_zone: str = "",
    guard: Guard | None = None,
) -> dict[str, Any]:
    backend = backend_for(account, guard)
    zone = login_zone(account, time_zone)
    since, until = event_times(start, end, zone)
    draft = NewEvent(
        subject=_written(subject, "subject", MAX_SUBJECT_CHARS, required=True),
        start=since,
        end=until,
        attendees=_invitees(backend, account, attendees),
        location=_written(location, "location", MAX_LOCATION_CHARS),
        body=_written(body, "body", MAX_WRITE_BODY_CHARS),
        calendar_id=calendar_id or None,
    )
    return backend.create(draft)


def update_event(
    account: Account,
    *,
    event_id: str,
    subject: str,
    start: str,
    end: str,
    attendees: Sequence[str],
    current_subject: str,
    current_start: str,
    remove_attendees: Sequence[str] = (),
    resources: Sequence[str] = (),
    location: str | None = None,
    body: str | None = None,
    comment: str = "",
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Set the event to the state given (title, times, attendees; place and
    description only when given). Only the organizer may; a recurring event
    is refused. Bound to what was approved: the event must still have
    `current_subject`, `current_start` and exactly the rooms and resources
    `resources` names (they keep their place and take the new time), and
    `remove_attendees` must name exactly who the new `attendees` leave out."""
    backend = backend_for(account, guard)
    zone = login_zone(account)
    _refuse_recurring(None, event_id)
    since, until = event_times(start, end, zone)
    for value in (current_subject, current_start):
        if not isinstance(value, str) or not value.strip():
            raise MailError("`current_subject` and `current_start` are required.")
    change = EventChange(
        subject=_written(subject, "subject", MAX_SUBJECT_CHARS, required=True),
        start=since,
        end=until,
        attendees=_invitees(backend, account, attendees),
        location=None if location is None else _written(location, "location", MAX_LOCATION_CHARS),
        body=None if body is None else _written(body, "body", MAX_WRITE_BODY_CHARS),
        comment=_written(comment, "comment", MAX_COMMENT_CHARS),
    )
    own = backend.own_addresses()
    event, version = backend.event(event_id)
    _refuse_recurring(event, event_id)
    _require_organizer(event, own)
    _refuse_hidden(event, "change")
    check_binding(
        event, own, zone, subject=current_subject, start=current_start, resources=resources
    )
    _check_removed(event, own, change, remove_attendees)
    return backend.update(event_id, version, change)


def cancel_event(
    account: Account,
    *,
    event_id: str,
    subject: str,
    start: str,
    attendees: Sequence[str],
    resources: Sequence[str] = (),
    comment: str = "",
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Mark the event cancelled (never delete it), after checking it is the
    one approved: same title, start, attendees, and rooms and resources
    (which are told of the cancellation too)."""
    backend = backend_for(account, guard)
    zone = login_zone(account)
    comment = _written(comment, "comment", MAX_COMMENT_CHARS)
    _refuse_recurring(None, event_id)
    own = backend.own_addresses()
    event, version = backend.event(event_id)
    _refuse_recurring(event, event_id)
    _require_organizer(event, own)
    _refuse_hidden(event, "cancel")
    check_binding(
        event, own, zone, subject=subject, start=start, attendees=attendees, resources=resources
    )
    return backend.cancel(event_id, version, comment)


def respond_to_invite(
    account: Account,
    *,
    event_id: str,
    response: str,
    subject: str,
    start: str,
    organizer: str,
    comment: str = "",
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Answer an invitation, after checking it is the one approved: same
    title, start and organizer. A recurring invitation is answered as a
    whole, by its series id; an occurrence id is refused."""
    if response not in RESPONSES:
        raise MailError("`response` must be accept, decline or tentative.")
    if isinstance(event_id, str) and "#" in event_id:
        series = event_id.partition("#")[0]
        raise MailError(
            "An answer applies to the whole series of a recurring invitation: call "
            f"again with the series id `{series}` and the series' first start "
            "(calendar_get_event shows it)."
        )
    backend = backend_for(account, guard)
    zone = login_zone(account)
    comment = _written(comment, "comment", MAX_COMMENT_CHARS)
    event, version = backend.event(event_id)
    _refuse_unclear_organizer(event)
    check_binding(
        event, backend.own_addresses(), zone, subject=subject, start=start, organizer=organizer
    )
    return backend.respond(event_id, version, response, comment)
