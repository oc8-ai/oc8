"""The calendar over CalDAV (RFC 4791): the `CalendarBackend` for a login
with a CalDAV URL.

* **Scoping.** Only collections of the account's own home that take VEVENT
  are read (`dav.discover`). An event id is the absolute URL of its `.ics`
  (`Collection.href` + name), and every id a call is given goes through
  `dav.resolve_member` before any request touches it; ids of occurrences
  add `#<RECURRENCE-ID in UTC>`.
* **Recurrence.** A listing asks the server to expand recurring events
  (`<C:expand>`) inside the `time-range`, both in UTC, so occurrences come
  back one by one. A server that ignores expand returns the series itself:
  it is shown once, `recurring: true`, with a note. Nothing here expands an
  RRULE.
* **Time zones.** Times are read with `ical.to_datetime`, which reads a
  TZID that is not an IANA name (Outlook's Windows names) in the login's
  zone and says so in the notes.

One backend serves one tool call: it discovers the home once, and keeps
its `WebClient` only for that call.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import calendar as model
from . import dav, ical
from .dav import CALDAV, Collection, DavHome, DavResponse
from .mailbox import Account, Guard, MailError
from .webclient import WebClient

_CALENDAR_DATA = f"{{{CALDAV}}}calendar-data"
_ETAG = "{DAV:}getetag"
#: The part of an occurrence id after `#`: a UTC date-time or a date.
_RECURRENCE = re.compile(r"[0-9]{8}(?:T[0-9]{6}Z)?")
_DURATION = re.compile(
    r"([+-])?P(?:([0-9]{1,6})W)?(?:([0-9]{1,6})D)?"
    r"(?:T(?:([0-9]{1,6})H)?(?:([0-9]{1,6})M)?(?:([0-9]{1,6})S)?)?"
)
_PARTSTAT = {"accepted", "declined", "tentative", "delegated", "needs-action"}
_STATUS = {"confirmed", "tentative", "cancelled"}
_ONE_LINE = 500
_MAX_ATTENDEES_SHOWN = 200
NOT_AN_EVENT = MailError("That is not an event id from calendar_list_events or calendar_get_event.")


def _text(prop: ical.Prop | None, limit: int | None = _ONE_LINE) -> str:
    if prop is None:
        return ""
    value = ical.text_value(prop)
    if limit is None:
        return value.strip()
    return " ".join(value.split())[:limit]


def _mailto(value: str) -> str:
    """The address of a `mailto:` calendar user, lower-cased; "" otherwise."""
    if value[:7].lower() != "mailto:":
        return ""
    address = value[7:].strip().lower()
    return address if 0 < len(address) <= 254 and address.count("@") == 1 else ""


def _duration(value: str) -> timedelta | None:
    match = _DURATION.fullmatch(value.strip().upper())
    if not match or value.strip().upper() in ("P", "PT", "+P", "-P"):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -delta if match.group(1) == "-" else delta


def recurrence_key(prop: ical.Prop, zone: ZoneInfo) -> str:
    """A RECURRENCE-ID as an id suffix: UTC `YYYYMMDDTHHMMSSZ`, or `YYYYMMDD`."""
    value, all_day = ical.to_datetime(prop, zone)
    if all_day or not isinstance(value, datetime):
        return f"{value.year:04d}{value.month:02d}{value.day:02d}"
    return ical.utc_stamp(value)


def _repeats(component: ical.Component) -> bool:
    return bool(component.find("RRULE") or component.find("RDATE"))


class CalDavCalendar:
    """A login's calendars on its CalDAV server."""

    def __init__(self, account: Account, guard: Guard | None) -> None:
        self.account = account
        self.guard = guard
        self.zone = model.login_zone(account)
        self._opened: tuple[WebClient, DavHome] | None = None

    # --- the account -------------------------------------------------------------

    def _open(self) -> tuple[WebClient, DavHome]:
        if self._opened is None:
            client = dav.client_for(self.account, "calendar", self.guard)
            home = dav.discover(client, self.account.caldav_url, "calendar")
            self._opened = (client, home)
        return self._opened

    @staticmethod
    def _event_calendars(home: DavHome) -> list[Collection]:
        return [c for c in home.collections if "VEVENT" in c.components]

    def _own(self, home: DavHome) -> set[str]:
        return set(home.addresses) | self.account.own_addresses

    def _pick(self, home: DavHome, calendar_id: str | None) -> list[Collection]:
        calendars = self._event_calendars(home)
        if not calendar_id:
            return calendars
        for collection in calendars:
            if dav.same_resource(collection.href, calendar_id):
                return [collection]
        raise MailError(
            "That is not one of your calendars; use an id from calendar_list_calendars."
        )

    def _locate(self, home: DavHome, event_id: str) -> tuple[Collection, str, str]:
        """The calendar, the `.ics` URL and the recurrence key ("" for the
        whole event) of an event id; refused unless it is directly inside one
        of the account's own event calendars."""
        if not isinstance(event_id, str) or not event_id:
            raise NOT_AN_EVENT
        href, _, recurrence = event_id.partition("#")
        if "#" in event_id and not _RECURRENCE.fullmatch(recurrence):
            raise NOT_AN_EVENT
        collection, url = dav.resolve_member(home, href)
        if "VEVENT" not in collection.components:
            raise MailError("That id is not in one of your calendars or address books.")
        return collection, url, recurrence

    # --- reading -------------------------------------------------------------------

    def calendars(self) -> list[dict[str, Any]]:
        _, home = self._open()
        return [
            {"id": c.href, "name": c.name, "writable": c.writable, "color": c.color}
            for c in self._event_calendars(home)
        ]

    def events(
        self, start: datetime, end: datetime, calendar_id: str | None, text: str, limit: int
    ) -> tuple[list[model.Event], list[str]]:
        client, home = self._open()
        own = self._own(home)
        notes: list[str] = []
        found: list[model.Event] = []
        unreadable = 0
        query = _query(start, end)
        needle = text.casefold()
        for collection in self._pick(home, calendar_id):
            for response in dav.report(client, collection.href, query):
                if response.status != 200 or not _member_of(home, collection, response.href):
                    continue
                try:
                    root = self._parse(response)
                except MailError:
                    unreadable += 1
                    continue
                for component in _vevents(root):
                    try:
                        event = self._event(component, response.href, collection, own, notes)
                    except MailError:
                        unreadable += 1
                        continue
                    if event is None:
                        continue
                    if component.first("RECURRENCE-ID") is None and _repeats(component):
                        if model.UNEXPANDED not in notes:
                            notes.append(model.UNEXPANDED)
                    if needle and not _matches(event, needle):
                        continue
                    found.append(event)
        if unreadable:
            notes.append(f"{unreadable} event(s) could not be read and are left out.")
        found.sort(key=lambda e: (model.as_datetime(e.start, self.zone), e.id))
        if len(found) > limit:
            notes.append(
                f"{len(found) - limit} more event(s) in this range are not shown; "
                "narrow the range or the text."
            )
            found = found[:limit]
        return found, notes

    def event(self, event_id: str) -> tuple[model.Event, str]:
        event, etag, _ = self._read(event_id)
        return event, etag

    def _read(self, event_id: str) -> tuple[model.Event, str, ical.Component]:
        """The event (or occurrence), its ETag and the whole calendar object."""
        client, home = self._open()
        collection, url, recurrence = self._locate(home, event_id)
        body = _multiget(urlsplit(url).path)
        match: DavResponse | None = None
        for response in dav.report(client, collection.href, body):
            if dav.same_resource(response.href, url):
                match = response
        if match is None or match.status == 404 or not match.text(_CALENDAR_DATA):
            raise MailError("That event was not found; it may have been deleted or moved.")
        root = self._parse(match)
        own = self._own(home)
        notes: list[str] = []
        components = _vevents(root)
        if not components:
            raise MailError("That event was not found; it may have been deleted or moved.")
        if recurrence:
            event = self._occurrence(components, recurrence, url, collection, own, notes)
        else:
            master = next(
                (c for c in components if c.first("RECURRENCE-ID") is None), components[0]
            )
            event = self._event(master, url, collection, own, notes)
        if event is None:
            raise MailError("That event cannot be read.")
        return event, match.text(_ETAG), root

    def _occurrence(
        self,
        components: Sequence[ical.Component],
        recurrence: str,
        url: str,
        collection: Collection,
        own: set[str],
        notes: list[str],
    ) -> model.Event | None:
        """One occurrence: its own VEVENT when the series overrides it, else
        the series moved to that time (keeping its length)."""
        master: ical.Component | None = None
        for component in components:
            prop = component.first("RECURRENCE-ID")
            if prop is None:
                master = master or component
            elif recurrence_key(prop, self.zone) == recurrence:
                return self._event(component, url, collection, own, notes)
        if master is None or not _repeats(master):
            raise MailError("That occurrence was not found; list the events again.")
        series = self._event(master, url, collection, own, notes)
        if series is None:
            return None
        if len(recurrence) == 8:
            start: datetime | date = date(
                int(recurrence[:4]), int(recurrence[4:6]), int(recurrence[6:8])
            )
        else:
            start = datetime.strptime(recurrence, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        length = model.as_datetime(series.end, self.zone) - model.as_datetime(
            series.start, self.zone
        )
        if isinstance(start, datetime):
            end: datetime | date = start + length
        else:
            end = start + timedelta(days=max(1, length.days))
        return model.Event(
            id=f"{url}#{recurrence}",
            calendar_id=series.calendar_id,
            subject=series.subject,
            start=start,
            end=end,
            all_day=not isinstance(start, datetime),
            location=series.location,
            body=series.body,
            organizer=series.organizer,
            attendees=series.attendees,
            my_status=series.my_status,
            status=series.status,
            recurring=True,
            transparent=series.transparent,
        )

    def _parse(self, response: DavResponse) -> ical.Component:
        data = response.text(_CALENDAR_DATA).encode("utf-8")
        root = ical.parse(data, max_bytes=dav.MAX_OBJECT_BYTES)
        if root.name != "VCALENDAR":
            raise MailError("The calendar server sent something that is not an event.")
        return root

    def _event(
        self,
        component: ical.Component,
        url: str,
        collection: Collection,
        own: set[str],
        notes: list[str],
    ) -> model.Event | None:
        """The neutral event of one VEVENT; None when it has no start."""
        dtstart = component.first("DTSTART")
        if dtstart is None:
            return None
        start, all_day = ical.to_datetime(dtstart, self.zone, notes)
        dtend = component.first("DTEND")
        duration = component.first("DURATION")
        end: datetime | date
        if dtend is not None:
            end = ical.to_datetime(dtend, self.zone, notes)[0]
        elif duration is not None and (delta := _duration(duration.value)) is not None:
            end = start + delta
        else:
            end = start + timedelta(days=1) if all_day else start
        if type(end) is not type(start):
            end = start + timedelta(days=1) if all_day else model.as_datetime(end, self.zone)
        recurrence = component.first("RECURRENCE-ID")
        event_id = url if recurrence is None else f"{url}#{recurrence_key(recurrence, self.zone)}"
        organizer = component.first("ORGANIZER")
        attendees: list[model.Attendee] = []
        my_status: str | None = None
        for prop in component.find("ATTENDEE"):
            email = _mailto(prop.value)
            if not email:
                continue
            status = (prop.params.get("PARTSTAT") or ["needs-action"])[0].lower()
            status = status if status in _PARTSTAT else "needs-action"
            if email in own and my_status is None:
                my_status = status
            if len(attendees) < _MAX_ATTENDEES_SHOWN:
                name = " ".join((prop.params.get("CN") or [""])[0].split())[:200]
                attendees.append(model.Attendee(email, name, status))
        status = _text(component.first("STATUS")).lower() or "confirmed"
        transp = _text(component.first("TRANSP")).upper()
        return model.Event(
            id=event_id,
            calendar_id=collection.href,
            subject=_text(component.first("SUMMARY")),
            start=start,
            end=end,
            all_day=all_day,
            location=_text(component.first("LOCATION")),
            body=_text(component.first("DESCRIPTION"), None),
            organizer=_mailto(organizer.value) if organizer is not None else "",
            attendees=tuple(attendees),
            my_status=my_status,
            status=status if status in _STATUS else "confirmed",
            recurring=recurrence is not None or _repeats(component),
            transparent=transp == "TRANSPARENT",
        )

    # --- writing ---------------------------------------------------------------------

    def create(self, draft: model.NewEvent) -> dict[str, Any]:
        raise MailError("Creating events is not available yet.")

    def update(self, event_id: str, version: str, change: model.EventChange) -> dict[str, Any]:
        raise MailError("Changing events is not available yet.")

    def cancel(self, event_id: str, version: str, comment: str) -> dict[str, Any]:
        raise MailError("Cancelling events is not available yet.")

    def respond(self, event_id: str, version: str, response: str, comment: str) -> dict[str, Any]:
        raise MailError("Answering invitations is not available yet.")


# --- helpers ---------------------------------------------------------------------------


def _vevents(root: ical.Component) -> list[ical.Component]:
    return [c for c in root.children if c.name == "VEVENT"]


def _matches(event: model.Event, needle: str) -> bool:
    return any(needle in field.casefold() for field in (event.subject, event.location, event.body))


def _member_of(home: DavHome, collection: Collection, href: str) -> bool:
    try:
        found, _ = dav.resolve_member(home, href)
    except MailError:
        return False
    return found.href == collection.href


def _query(start: datetime, end: datetime) -> bytes:
    """A calendar-query for the VEVENTs overlapping [start, end), expanded."""
    since, until = ical.utc_stamp(start), ical.utc_stamp(end)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:getetag/><c:calendar-data>"
        f'<c:expand start="{since}" end="{until}"/>'
        "</c:calendar-data></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
        f'<c:time-range start="{since}" end="{until}"/>'
        "</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
    ).encode()


def _multiget(path: str) -> bytes:
    """A calendar-multiget for the one `.ics` at `path` (already percent-encoded)."""
    safe = path.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
        f"<d:href>{safe}</d:href></c:calendar-multiget>"
    ).encode()
