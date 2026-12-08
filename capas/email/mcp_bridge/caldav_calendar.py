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
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from . import calendar as model
from . import dav, ical, text_clean
from .calendar_shared import CHANGED, NOT_AN_EVENT, READ_ONLY, parse_duration
from .dav import CALDAV, Collection, DavHome, DavResponse, canonical
from .mailbox import Account, Guard, MailError, is_plain_address
from .webclient import WebClient

_CALENDAR_DATA = f"{{{CALDAV}}}calendar-data"
_ETAG = "{DAV:}getetag"
#: The part of an occurrence id after `#`: a UTC date-time or a date.
_RECURRENCE = re.compile(r"[0-9]{8}(?:T[0-9]{6}Z)?")
_PARTSTAT = {"accepted", "declined", "tentative", "delegated", "needs-action"}
_STATUS = {"confirmed", "tentative", "cancelled"}
_ONE_LINE = 500
PRODID = "-//oc8//email capa//EN"
_NAME_BAD = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029"]')


def _text(prop: ical.Prop | None, limit: int | None = _ONE_LINE) -> str:
    """A TEXT property cleaned (`text_clean`): one line cut at `limit`, or
    with its line breaks when `limit` is None."""
    if prop is None:
        return ""
    value = ical.text_value(prop)
    if limit is None:
        return text_clean.block(value)[0]
    return text_clean.line(value, limit)


def _mailto(value: str) -> str:
    """The address of a `mailto:` calendar user, lower-cased, when it is a
    plain mail address (`mailbox.is_plain_address`); "" otherwise."""
    if value[:7].lower() != "mailto:":
        return ""
    # Checked before lower-casing: some non-ASCII letters (the Kelvin sign)
    # lower-case to ASCII ones.
    address = value[7:].strip()
    return address.lower() if is_plain_address(address) else ""


def _bad_mailto(value: str) -> bool:
    """Whether `value` is a `mailto:` URI whose address is not a plain one."""
    return value[:7].lower() == "mailto:" and not _mailto(value)


def _plain_href(href: str) -> bool:
    """Whether `href`, decoded, has only printable characters."""
    return unquote(href).isprintable()


def recurrence_key(prop: ical.Prop, zone: ZoneInfo, notes: list[str]) -> str:
    """A RECURRENCE-ID as an id suffix: UTC `YYYYMMDDTHHMMSSZ`, or `YYYYMMDD`.
    Raises `MailError` when it cannot be read."""
    value, all_day = ical.to_datetime(prop, zone, notes)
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

    def own_addresses(self) -> set[str]:
        """The account's calendar-user-address-set and the login's addresses."""
        return self._own(self._open()[1])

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
            raise MailError(NOT_AN_EVENT)
        href, _, recurrence = event_id.partition("#")
        if "#" in event_id and not _RECURRENCE.fullmatch(recurrence):
            raise MailError(NOT_AN_EVENT)
        try:
            located: tuple[Collection, str] | None = dav.resolve_issued(home, href)
        except MailError:
            located = None
        if located is None:
            raise MailError(NOT_AN_EVENT)
        collection, url = located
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
                if response.status != 200:
                    continue
                if not _plain_href(response.href):
                    unreadable += 1  # an id with hidden or control characters
                    continue
                if not _member_of(home, collection, response.href):
                    continue
                try:
                    root = self._parse(response)
                except MailError:
                    unreadable += 1
                    continue
                href = canonical(response.href)
                for component in _vevents(root):
                    try:
                        event = self._event(component, href, collection, own, notes)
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
            notes.append(model.more_note(len(found) - limit))
            found = found[:limit]
        return found, notes

    def event(self, event_id: str) -> tuple[model.Event, str]:
        event, etag, _ = self._read(event_id)
        return event, etag

    def _read(self, event_id: str) -> tuple[model.Event, str, ical.Component]:
        """The event (or occurrence), its ETag and the whole calendar object."""
        client, home = self._open()
        collection, url, recurrence = self._locate(home, event_id)
        match = self._fetch(client, collection, url, _multiget(urlsplit(url).path))
        root = self._parse(match)
        own = self._own(home)
        notes: list[str] = []
        components = _vevents(root)
        if not components:
            raise MailError("That event was not found; it may have been deleted or moved.")
        event: model.Event | None
        if recurrence:
            event = self._override(components, recurrence, url, collection, own, notes)
            if event is None:
                # Not overridden: only an occurrence the server itself
                # returns when asked to expand around it counts.
                body = _multiget(urlsplit(url).path, _around(recurrence))
                expanded = self._parse(self._fetch(client, collection, url, body))
                event = self._override(_vevents(expanded), recurrence, url, collection, own, notes)
            if event is None:
                raise MailError("That occurrence was not found; list the events again.")
        else:
            event = self._event(_master(root), url, collection, own, notes)
        if event is None:
            raise MailError("That event cannot be read.")
        return event, match.text(_ETAG), root

    @staticmethod
    def _fetch(client: WebClient, collection: Collection, url: str, body: bytes) -> DavResponse:
        match: DavResponse | None = None
        for response in dav.report(client, collection.href, body):
            if dav.same_resource(response.href, url):
                match = response
        if match is None or match.status == 404 or not match.text(_CALENDAR_DATA):
            raise MailError("That event was not found; it may have been deleted or moved.")
        return match

    def _override(
        self,
        components: Sequence[ical.Component],
        recurrence: str,
        url: str,
        collection: Collection,
        own: set[str],
        notes: list[str],
    ) -> model.Event | None:
        """The VEVENT whose RECURRENCE-ID is `recurrence`, as an event; None
        when there is none (a RECURRENCE-ID that cannot be read is skipped)."""
        for component in components:
            prop = component.first("RECURRENCE-ID")
            if prop is None:
                continue
            try:
                key = recurrence_key(prop, self.zone, notes)
            except MailError:
                continue
            if key == recurrence:
                return self._event(component, url, collection, own, notes)
        return None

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
        elif duration is not None and (delta := parse_duration(duration.value)) is not None:
            end = start + delta
        else:
            end = start + timedelta(days=1) if all_day else start
        if type(end) is not type(start):
            end = start + timedelta(days=1) if all_day else model.as_datetime(end, self.zone)
        recurrence = component.first("RECURRENCE-ID")
        event_id = (
            url if recurrence is None else f"{url}#{recurrence_key(recurrence, self.zone, notes)}"
        )
        organizer = component.first("ORGANIZER")
        attendees: list[model.Attendee] = []
        my_status: str | None = None
        resources: list[str] = []
        hidden = 0
        # One attendee per address, however often (and in whichever case or
        # `mailto:` spelling) it is listed, as over JMAP; first seen first.
        merged: dict[str, tuple[str, set[str]]] = {}
        for prop in component.find("ATTENDEE"):
            email = _mailto(prop.value)
            if not email and _bad_mailto(prop.value):
                hidden += 1  # an address that cannot be shown as it is
                continue
            if not email:
                if len(resources) < model.MAX_ATTENDEES_SHOWN:
                    resources.append(text_clean.line(prop.value, _ONE_LINE))
                else:
                    hidden += 1
                continue
            status = (prop.params.get("PARTSTAT") or ["needs-action"])[0].lower()
            status = status if status in _PARTSTAT else "needs-action"
            name = text_clean.line((prop.params.get("CN") or [""])[0], 200)
            known, statuses = merged.setdefault(email, (name, set()))
            if not known and name:
                merged[email] = (name, statuses)
            statuses.add(status)
        for email, (name, statuses) in merged.items():
            # Repeated lines that disagree on the answer count as no answer
            # (needs-action): neither an acceptance nor a refusal is claimed,
            # and this mailbox's own time stays busy. ROLE is not read, so a
            # repeat in another role (NON-PARTICIPANT, say) never hides the
            # attendee: whoever is listed at all is shown, once, and counts
            # once towards `MAX_ATTENDEES_SHOWN`.
            status = next(iter(statuses)) if len(statuses) == 1 else "needs-action"
            if email in own and my_status is None:
                my_status = status
            if len(attendees) < model.MAX_ATTENDEES_SHOWN:
                attendees.append(model.Attendee(email, name, status))
            else:
                hidden += 1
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
            organizer_unclear=organizer is not None and _bad_mailto(organizer.value),
            attendees=tuple(attendees),
            my_status=my_status,
            status=status if status in _STATUS else "confirmed",
            recurring=recurrence is not None or _repeats(component),
            transparent=transp == "TRANSPARENT",
            resources=tuple(resources),
            hidden_attendees=hidden,
        )

    def availability(
        self, addresses: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, datetime]]]:
        """Other people's busy times are not asked for over CalDAV."""
        return {}

    # --- writing ---------------------------------------------------------------------

    def _writable(self, home: DavHome, calendar_id: str | None) -> Collection:
        if calendar_id:
            [collection] = self._pick(home, calendar_id)
            if not collection.writable:
                raise MailError(READ_ONLY)
            return collection
        for collection in self._event_calendars(home):
            if collection.writable:
                return collection
        raise MailError("None of your calendars may be written to by this mailbox.")

    def _organizer(self, home: DavHome) -> ical.Prop:
        """ORGANIZER for this mailbox: its sender address, which must be one
        of the account's calendar addresses when the server names them."""
        address = self.account.from_address.lower()
        if home.addresses and address not in home.addresses:
            raise MailError(
                f"The sender address {address} is not a calendar address of this "
                "account on the calendar server ("
                + ", ".join(sorted(home.addresses))
                + "), so it cannot invite people from it. Use one of those as the "
                "sender address of the login."
            )
        name = _NAME_BAD.sub("", self.account.from_name).strip()[:200]
        return ical.address_prop("ORGANIZER", address, name)

    def _result(
        self,
        url: str,
        etag: str,
        root: ical.Component,
        collection: Collection,
        home: DavHome,
        status: str,
        notes: list[str],
        *,
        reaches: bool,
        reply: bool = False,
    ) -> dict[str, Any]:
        """A write's answer: the event as written, or read again when the
        server gave no ETag (it may have changed the data, RFC 4791 §5.3.4)."""
        if etag:
            master = _master(root)
            event = self._event(master, url, collection, self._own(home), notes)
        else:
            event = self._read(url)[0]
        if event is None:
            raise MailError("The event was saved, but it cannot be read back.")
        sent = reaches and home.auto_schedule
        if reaches and not home.auto_schedule:
            notes.append(
                "This server does not send your answer to the organizer; tell them yourself."
                if reply
                else "This server does not send invitations; tell the attendees yourself."
            )
        return {
            "id": url,
            "status": status,
            "invitations_sent": sent,
            "event": event.as_result(self.zone),
            "notes": notes,
        }

    def create(self, draft: model.NewEvent) -> dict[str, Any]:
        client, home = self._open()
        collection = self._writable(home, draft.calendar_id)
        domain = self.account.from_address.rpartition("@")[2].lower()
        token = uuid.uuid4()
        event = ical.Component(
            "VEVENT",
            [
                ical.Prop("UID", {}, f"{token}@{domain}"),
                _stamp(),
                *_times(draft.start, draft.end),
                ical.text_prop("SUMMARY", draft.subject),
            ],
            [],
        )
        if draft.location:
            event.props.append(ical.text_prop("LOCATION", draft.location))
        if draft.body:
            event.props.append(ical.text_prop("DESCRIPTION", draft.body))
        event.props += [ical.Prop("SEQUENCE", {}, "0"), ical.Prop("STATUS", {}, "CONFIRMED")]
        if draft.attendees:
            event.props.append(self._organizer(home))
            event.props += [_invitee(address) for address in draft.attendees]
        root = ical.Component(
            "VCALENDAR",
            [
                ical.Prop("VERSION", {}, "2.0"),
                ical.Prop("PRODID", {}, PRODID),
                ical.Prop("CALSCALE", {}, "GREGORIAN"),
            ],
            [event],
        )
        url = canonical(f"{collection.href}{token.hex}.ics")
        dav.resolve_member(home, url)
        etag = dav.put(client, url, ical.serialize(root), etag=None, create=True)
        return self._result(
            url, etag, root, collection, home, "created", [], reaches=bool(draft.attendees)
        )

    def _for_write(
        self, event_id: str, version: str, *, series: bool = False
    ) -> tuple[WebClient, DavHome, Collection, str, ical.Component]:
        """The client, home, calendar, URL and calendar object to change,
        read again: refused when the calendar is read-only, when it changed
        since `version` was read, and (unless `series`) when it recurs."""
        client, home = self._open()
        collection, url, recurrence = self._locate(home, event_id)
        if not collection.writable:
            raise MailError(READ_ONLY)
        if recurrence:
            raise MailError(
                "Answer a recurring invitation by its series id, without the part after #."
                if series
                else model.RECURRING
            )
        _, etag, root = self._read(url)
        if not etag or etag != version:
            raise MailError(CHANGED)
        events = _vevents(root)
        if not series and (
            len(events) != 1 or _repeats(events[0]) or events[0].first("RECURRENCE-ID")
        ):
            raise MailError(model.RECURRING)
        return client, home, collection, url, root

    def update(self, event_id: str, version: str, change: model.EventChange) -> dict[str, Any]:
        client, home, collection, url, root = self._for_write(event_id, version)
        event = _master(root)
        own = self._own(home)
        _require_organizer(event, own)
        before = self._event(event, url, collection, own, [])
        moved = before is None or not (
            _same_time(before.start, change.start) and _same_time(before.end, change.end)
        )
        _set(event, "SUMMARY", ical.text_prop("SUMMARY", change.subject))
        start, end = _times(change.start, change.end)
        _set(event, "DTSTART", start)
        _set(event, "DTEND", end)
        _set(event, "DURATION", None)
        if change.location is not None:
            location = change.location
            _set(event, "LOCATION", ical.text_prop("LOCATION", location) if location else None)
        if change.body is not None:
            body = change.body
            _set(event, "DESCRIPTION", ical.text_prop("DESCRIPTION", body) if body else None)
        # Kept in their place: our own lines, rooms and other non-mail
        # attendees (byte for byte), and the mail attendees still invited;
        # a new time asks those again (RFC 5546 §2.1.4). New ones follow.
        wanted = set(change.attendees)
        attendees: list[ical.Prop] = []
        present: set[str] = set()
        removed = False
        for prop in event.find("ATTENDEE"):
            address = _mailto(prop.value)
            if not address or address in own:
                attendees.append(prop)
            elif address in wanted and address not in present:
                if moved:
                    prop.params["PARTSTAT"] = ["NEEDS-ACTION"]
                    prop.params["RSVP"] = ["TRUE"]
                attendees.append(prop)
                present.add(address)
            else:
                removed = removed or address not in wanted
        attendees += [_invitee(a) for a in change.attendees if a not in present]
        _set_all(event, "ATTENDEE", attendees)
        if change.attendees and event.first("ORGANIZER") is None:
            _set(event, "ORGANIZER", self._organizer(home))
        comment = change.comment
        _set(event, "COMMENT", ical.text_prop("COMMENT", comment) if comment else None)
        _bump(event)
        etag = dav.put(client, url, ical.serialize(root), etag=version, create=False)
        reaches = bool(change.attendees) or removed
        return self._result(url, etag, root, collection, home, "updated", [], reaches=reaches)

    def cancel(self, event_id: str, version: str, comment: str) -> dict[str, Any]:
        client, home, collection, url, root = self._for_write(event_id, version)
        event = _master(root)
        _require_organizer(event, self._own(home))
        _set(event, "STATUS", ical.Prop("STATUS", {}, "CANCELLED"))
        _set(event, "COMMENT", ical.text_prop("COMMENT", comment) if comment else None)
        _bump(event)
        # Never a DELETE: the cancelled event stays, and the server tells
        # the attendees (RFC 6638).
        etag = dav.put(client, url, ical.serialize(root), etag=version, create=False)
        reaches = any(_mailto(p.value) not in self._own(home) for p in event.find("ATTENDEE"))
        return self._result(url, etag, root, collection, home, "cancelled", [], reaches=reaches)

    def respond(self, event_id: str, version: str, response: str, comment: str) -> dict[str, Any]:
        partstat = model.RESPONSES.get(response)
        if partstat is None:
            raise MailError("`response` must be accept, decline or tentative.")
        client, home, collection, url, root = self._for_write(event_id, version, series=True)
        own = self._own(home)
        answered = False
        for event in _vevents(root):
            for prop in event.find("ATTENDEE"):
                if _mailto(prop.value) in own:
                    prop.params["PARTSTAT"] = [partstat]
                    answered = True
        if not answered:
            raise MailError("You are not invited to this event: no attendee is this mailbox.")
        master = _master(root)
        _set(master, "DTSTAMP", _stamp())
        if comment:
            _set(master, "COMMENT", ical.text_prop("COMMENT", comment))
        etag = dav.put(client, url, ical.serialize(root), etag=version, create=False)
        notes: list[str] = []
        if _repeats(master):
            notes.append("This is a recurring invitation: your answer applies to the whole series.")
        return self._result(
            url, etag, root, collection, home, response, notes, reaches=True, reply=True
        )


# --- helpers ---------------------------------------------------------------------------


def _same_time(a: datetime | date, b: datetime | date) -> bool:
    """The same instant (aware times) or the same date; a date is never a time."""
    if isinstance(a, datetime) != isinstance(b, datetime):
        return False
    return a == b


def _require_organizer(event: ical.Component, own: set[str]) -> None:
    organizer = event.first("ORGANIZER")
    if organizer is not None and _mailto(organizer.value) not in own:
        raise MailError(model.NOT_ORGANIZER)


def _master(root: ical.Component) -> ical.Component:
    events = _vevents(root)
    if not events:
        raise MailError("That calendar object holds no event.")
    return next((c for c in events if c.first("RECURRENCE-ID") is None), events[0])


def _stamp() -> ical.Prop:
    return ical.Prop("DTSTAMP", {}, ical.utc_stamp(datetime.now(UTC)))


def _times(start: datetime | date, end: datetime | date) -> tuple[ical.Prop, ical.Prop]:
    """DTSTART and DTEND: UTC (`…Z`) or `VALUE=DATE`, so no VTIMEZONE is needed."""

    def one(name: str, value: datetime | date) -> ical.Prop:
        if isinstance(value, datetime):
            return ical.Prop(name, {}, ical.utc_stamp(value))
        return ical.Prop(name, {"VALUE": ["DATE"]}, f"{value:%Y%m%d}")

    return one("DTSTART", start), one("DTEND", end)


def _invitee(address: str) -> ical.Prop:
    return ical.address_prop("ATTENDEE", address, RSVP="TRUE", PARTSTAT="NEEDS-ACTION")


def _set(component: ical.Component, name: str, prop: ical.Prop | None) -> None:
    """Put `prop` where the first `name` was (else at the end), dropping
    every other `name`; None removes them all."""
    _set_all(component, name, [] if prop is None else [prop])


def _set_all(component: ical.Component, name: str, props: list[ical.Prop]) -> None:
    at = next((i for i, p in enumerate(component.props) if p.key == name), None)
    rest = [p for p in component.props if p.key != name]
    if at is None:
        at = len(rest)
    else:
        at = sum(1 for p in component.props[:at] if p.key != name)
    component.props = rest[:at] + props + rest[at:]


def _bump(event: ical.Component) -> None:
    """SEQUENCE + 1 and a new DTSTAMP: an organizer's change (RFC 5545 §3.8.7.4)."""
    current = event.first("SEQUENCE")
    value = int(current.value) if current is not None and current.value.isdigit() else 0
    _set(event, "SEQUENCE", ical.Prop("SEQUENCE", {}, str(value + 1)))
    _set(event, "DTSTAMP", _stamp())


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


def _around(recurrence: str) -> tuple[datetime, datetime]:
    """A window around an occurrence's RECURRENCE-ID key, for expand: a day
    either side, so an all-day occurrence in any zone is inside it."""
    if len(recurrence) == 8:
        at = datetime(int(recurrence[:4]), int(recurrence[4:6]), int(recurrence[6:8]), tzinfo=UTC)
    else:
        at = datetime.strptime(recurrence, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return at - timedelta(days=1), at + timedelta(days=2)


def _multiget(path: str, expand: tuple[datetime, datetime] | None = None) -> bytes:
    """A calendar-multiget for the one `.ics` at `path` (already
    percent-encoded); with `expand`, its occurrences in that window."""
    safe = path.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    data = "<c:calendar-data/>"
    if expand is not None:
        since, until = ical.utc_stamp(expand[0]), ical.utc_stamp(expand[1])
        data = f'<c:calendar-data><c:expand start="{since}" end="{until}"/></c:calendar-data>'
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        f"<d:prop><d:getetag/>{data}</d:prop>"
        f"<d:href>{safe}</d:href></c:calendar-multiget>"
    ).encode()
