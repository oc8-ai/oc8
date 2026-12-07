"""The calendar over JMAP Calendars (draft-ietf-jmap-calendars, events in
JSCalendar): the `CalendarBackend` of a JMAP login whose server advertises
`urn:ietf:params:jmap:calendars`, when the login names no CalDAV URL.

* **Ids.** Event and calendar ids are the server's JMAP ids, in the
  account the session names for calendars, and nothing else: an id that is
  not a JMAP `Id` (letters, digits, `-` and `_`) is refused before any
  request. An event must be in one of the account's calendars.
* **Listing.** `CalendarEvent/query` per subscribed calendar (`inCalendar`),
  with `after`/`before` in UTC and `expandRecurrences`, so occurrences come
  back one by one with synthetic ids (they carry `baseEventId`). A range
  longer than the account's `maxExpandedQueryDuration` is asked for in
  windows. A series the server did not expand is shown once, with a note.
* **Writes.** `CalendarEvent/set` with `sendSchedulingMessages` (the server
  sends the invitations, answers and cancellations, as a CalDAV server does
  with auto-scheduling) and, for an existing event, `ifInState` = the state
  read when the call was checked against the approval: a `stateMismatch` is
  "changed meanwhile". A cancel sets `status` to cancelled; nothing is ever
  destroyed. Recurring events and their occurrences are not written; an
  answer to a recurring invitation goes to the series.
* **Format.** Stalwart (v1.2.3) speaks the JSCalendar of the current drafts:
  a participant's address is `calendarAddress` and the organizer's is
  `organizerCalendarAddress`; RFC 8984 has `sendTo`/`replyTo` with `imip`
  instead. Both are written, and either is read.
* **Text.** The agent's text goes into JSON, so it cannot add properties;
  control characters are still dropped (titles and places are one line), as
  the server turns them into iCalendar for the invitations.

One backend serves one tool call, with the call's `WebClient` and session.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import calendar as model
from . import jmap, text_clean
from .calendar_shared import CHANGED, NOT_AN_EVENT, READ_ONLY, parse_duration
from .dav import COLOR
from .jmap import AVAILABILITY, CALENDARS, CORE, PRINCIPALS, MethodError, Session
from .mailbox import Account, Guard, MailError, is_plain_address
from .webclient import WebClient

USING = [CORE, CALENDARS]
#: A JMAP `Id` (RFC 8620 §1.2).
_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
_KIND = re.compile(r"[A-Za-z0-9:._-]{1,100}")
_LINE_BREAKS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_BLOCK_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_NAME_BAD = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029"]')
_LOCAL = "%Y-%m-%dT%H:%M:%S"
_PARTSTAT = {"accepted", "declined", "tentative", "delegated", "needs-action"}
_STATUS = {"confirmed", "tentative", "cancelled"}
_ATTENDING = ("attendee", "optional", "informational", "chair")
_RECURRENCE = ("recurrenceRule", "recurrenceRules", "recurrenceDates", "recurrenceOverrides")
_ONE_LINE = 500
PROPERTIES = [
    "id",
    "calendarIds",
    "uid",
    "title",
    "description",
    "start",
    "timeZone",
    "duration",
    "showWithoutTime",
    "utcStart",
    "utcEnd",
    "status",
    "freeBusyStatus",
    "sequence",
    "locations",
    "participants",
    "organizerCalendarAddress",
    "replyTo",
    # Not `recurrenceOverrides`: it may not be asked for with `utcStart`
    # (the draft says so, and Stalwart refuses the call).
    *(key for key in _RECURRENCE if key != "recurrenceOverrides"),
    "recurrenceId",
    "baseEventId",
]
NO_COMMENT = (
    "This calendar takes no comment: comments cannot be sent over JMAP Calendars; "
    "call again without one and write to them separately."
)
#: The most requests one range is split into, whatever window the server names.
MAX_WINDOWS = 64
#: The smallest window a range is split into.
MIN_WINDOW = timedelta(days=1)
NOT_FOUND = "That event was not found; it may have been deleted or moved."


def for_account(account: Account, guard: Guard | None) -> JmapCalendar | None:
    """The JMAP calendar of this login, or None when its server offers none."""
    client = jmap.client_for(account, guard)
    session = jmap.discover_session(account, client)
    account_id = session.account_for(CALENDARS)
    if CALENDARS not in session.capabilities or account_id is None:
        return None
    if not isinstance(_capabilities(session, account_id).get(CALENDARS), Mapping):
        return None
    return JmapCalendar(account, client, session, account_id)


def _capabilities(session: Session, account_id: str) -> Mapping[str, Any]:
    offered = session.accounts.get(account_id, {}).get("accountCapabilities")
    return offered if isinstance(offered, Mapping) else {}


def _max_span(session: Session, account_id: str, capability: str, key: str) -> timedelta | None:
    """A limit such as `maxExpandedQueryDuration`, when the account gives one."""
    caps = _capabilities(session, account_id).get(capability)
    value = caps.get(key) if isinstance(caps, Mapping) else None
    span = parse_duration(value) if isinstance(value, str) else None
    return span if span is not None and span > timedelta(0) else None


class JmapCalendar:
    """A login's calendars on its JMAP server."""

    def __init__(
        self, account: Account, client: WebClient, session: Session, account_id: str
    ) -> None:
        self.account = account
        self.client = client
        self.session = session
        self.account_id = account_id
        self.zone = model.login_zone(account)
        self._calendars: list[dict[str, Any]] | None = None
        self._identities: set[str] | None = None

    # --- requests -------------------------------------------------------------------

    def _call(
        self, calls: Sequence[tuple[str, dict[str, Any]]], using: Sequence[str] = USING
    ) -> list[tuple[str, dict[str, Any]]]:
        return jmap.call(self.client, self.session, using, calls)

    def _one(self, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
        for name, answer in self._call([(method, {"accountId": self.account_id, **arguments})]):
            if name == method:
                return answer
        raise MailError(f"The JMAP server did not answer {method}.")

    # --- the account ----------------------------------------------------------------

    def _all_calendars(self) -> list[dict[str, Any]]:
        if self._calendars is None:
            got = self._one("Calendar/get", {"ids": None})
            self._calendars = [
                c
                for c in got.get("list") or []
                if isinstance(c, dict) and isinstance(c.get("id"), str) and _ID.fullmatch(c["id"])
            ]
        return self._calendars

    def _subscribed(self) -> list[dict[str, Any]]:
        return [c for c in self._all_calendars() if c.get("isSubscribed") is not False]

    def _identity_addresses(self) -> set[str]:
        """The calendar addresses of the account's ParticipantIdentity objects."""
        if self._identities is None:
            try:
                got = self._one("ParticipantIdentity/get", {"ids": None})
            except MethodError:
                got = {}
            found = {_address(i) for i in got.get("list") or [] if isinstance(i, dict)}
            self._identities = found - {""}
        return self._identities

    def own_addresses(self) -> set[str]:
        """The account's participant identities and the login's addresses."""
        return self._identity_addresses() | self.account.own_addresses

    def _pick(self, calendar_id: str | None) -> list[dict[str, Any]]:
        calendars = self._subscribed()
        if not calendar_id:
            return calendars
        for found in calendars:
            if found["id"] == calendar_id:
                return [found]
        raise MailError(
            "That is not one of your calendars; use an id from calendar_list_calendars."
        )

    # --- reading -----------------------------------------------------------------------

    def calendars(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c["id"],
                "name": _one_line(c.get("name"))[:200],
                "writable": _may_write(c),
                "color": c["color"]
                if isinstance(c.get("color"), str) and COLOR.fullmatch(c["color"])
                else None,
            }
            for c in self._subscribed()
        ]

    def events(
        self, start: datetime, end: datetime, calendar_id: str | None, text: str, limit: int
    ) -> tuple[list[model.Event], list[str]]:
        calendars = self._pick(calendar_id)
        size = _max_span(self.session, self.account_id, CALENDARS, "maxExpandedQueryDuration")
        queries: list[tuple[str, dict[str, Any]]] = []
        for since, until in _windows(start, end, size):
            for found in calendars:
                condition: dict[str, Any] = {
                    "inCalendar": found["id"],
                    "after": _stamp(since),
                    "before": _stamp(until),
                }
                if text:
                    condition["text"] = text
                query = {
                    "accountId": self.account_id,
                    "filter": condition,
                    "sort": [{"property": "start", "isAscending": True}],
                    "expandRecurrences": True,
                    # No `timeZone`: Stalwart (v1.2.3) then reads `after` and
                    # `before` as local times of that zone, despite their Z.
                    "limit": limit,
                    "calculateTotal": True,
                }
                queries.append(("CalendarEvent/query", query))
        ids: list[str] = []
        # Ids that are not ours to give out (`_ID`): counted, never read.
        skipped: set[str] = set()
        beyond = 0
        for name, answer in self._call(queries) if queries else []:
            if name != "CalendarEvent/query":
                continue
            given = answer.get("ids")
            given = given if isinstance(given, list) else []
            got = [i for i in given if isinstance(i, str) and _ID.fullmatch(i)]
            skipped.update(repr(i) for i in given if i not in got)
            ids += got
            total = answer.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and total > len(given):
                beyond += total - len(given)
        ids = list(dict.fromkeys(ids))
        notes: list[str] = []
        found_events: list[model.Event] = []
        unreadable = len(skipped)
        if ids:
            own = self.own_addresses()
            listed = self._one("CalendarEvent/get", {"ids": ids, "properties": PROPERTIES})
            for obj in listed.get("list") or []:
                if not isinstance(obj, dict):
                    continue
                try:
                    event = self._event(obj, own, notes)
                except MailError:
                    event = None
                if event is None:
                    unreadable += 1
                    continue
                if not obj.get("baseEventId") and _repeats(obj) and model.UNEXPANDED not in notes:
                    notes.append(model.UNEXPANDED)
                found_events.append(event)
        if unreadable:
            notes.append(f"{unreadable} event(s) could not be read and are left out.")
        found_events.sort(key=lambda e: (model.as_datetime(e.start, self.zone), e.id))
        more = beyond + max(0, len(found_events) - limit)
        if more:
            notes.append(model.more_note(more))
        return found_events[:limit], notes

    def event(self, event_id: str) -> tuple[model.Event, str]:
        event, state, _ = self._read(event_id)
        return event, state

    def _read(self, event_id: str) -> tuple[model.Event, str, dict[str, Any]]:
        """The event, the state it was read in, and its JSCalendar object."""
        if not isinstance(event_id, str) or not _ID.fullmatch(event_id):
            raise MailError(NOT_AN_EVENT)
        # `recurrenceOverrides` cannot come with `utcStart`: asked for apart.
        answers = [
            answer
            for name, answer in self._call(
                [
                    (
                        "CalendarEvent/get",
                        {"accountId": self.account_id, "ids": [event_id], "properties": PROPERTIES},
                    ),
                    (
                        "CalendarEvent/get",
                        {
                            "accountId": self.account_id,
                            "ids": [event_id],
                            "properties": ["id", "recurrenceOverrides"],
                        },
                    ),
                ]
            )
            if name == "CalendarEvent/get"
        ]
        if len(answers) != 2:
            raise MailError("The JMAP server did not answer CalendarEvent/get.")
        got, extra = answers
        obj = _find(got, event_id)
        if obj is None:
            raise MailError(NOT_FOUND)
        overrides = (_find(extra, event_id) or {}).get("recurrenceOverrides")
        if overrides:
            obj = {**obj, "recurrenceOverrides": overrides}
        inside = _calendar_ids(obj)
        if inside and not inside & {c["id"] for c in self._all_calendars()}:
            raise MailError(NOT_AN_EVENT)
        event = self._event(obj, self.own_addresses(), [])
        if event is None:
            raise MailError("That event cannot be read.")
        state = got.get("state")
        return event, state if isinstance(state, str) else "", obj

    def _zone(self, name: Any, notes: list[str]) -> tzinfo:
        """The event's time zone; floating times (none) are in the login's."""
        if not isinstance(name, str) or not name:
            return self.zone
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            note = (
                "Some events name a time zone that is not known here; their times "
                f"are read in {model.zone_name(self.zone)}."
            )
            if note not in notes:
                notes.append(note)
            return self.zone

    def _event(self, obj: Mapping[str, Any], own: set[str], notes: list[str]) -> model.Event | None:
        """The neutral event of one JSCalendar object; None without an id or start."""
        event_id = obj.get("id")
        local = _local(obj.get("start"))
        if not isinstance(event_id, str) or not _ID.fullmatch(event_id) or local is None:
            return None
        raw = obj.get("duration")
        length = parse_duration(raw) if isinstance(raw, str) else None
        all_day = obj.get("showWithoutTime") is True
        start: datetime | date
        end: datetime | date
        if all_day:
            days = max(1, (length or timedelta(days=1)).days)
            start = local.date()
            end = start + timedelta(days=days)
        else:
            begin, finish = _utc(obj.get("utcStart")), _utc(obj.get("utcEnd"))
            if begin is None:
                begin = local.replace(tzinfo=self._zone(obj.get("timeZone"), notes))
                finish = None
            if finish is None:
                finish = begin.astimezone(UTC) + max(length or timedelta(0), timedelta(0))
            start, end = begin, max(begin, finish)
        organizer_unclear = _organizer_unclear(obj)
        organizer = "" if organizer_unclear else _organizer_of(obj)
        attendees: list[model.Attendee] = []
        resources: list[str] = []
        my_status: str | None = None
        hidden = 0
        seen: set[str] = set()
        people = obj.get("participants")
        for person in (people if isinstance(people, dict) else {}).values():
            if not isinstance(person, dict):
                continue
            if _conflicting(person) or _unclear(person) or (address := _address(person)) in seen:
                # Which address would be written to is unclear, or one
                # address is two participants: not shown, so not approved.
                hidden += 1
                continue
            if not address:
                if _attending(person) or not _is_owner(person):
                    if len(resources) < model.MAX_ATTENDEES_SHOWN:
                        resources.append(_label(person))
                    else:
                        hidden += 1
                continue
            seen.add(address)
            if not _attending(person) and (address == organizer or address in own):
                continue
            status = person.get("participationStatus")
            status = status if status in _PARTSTAT else "needs-action"
            if address in own and my_status is None:
                my_status = status
            if len(attendees) < model.MAX_ATTENDEES_SHOWN:
                name = _one_line(person.get("name"))[:200]
                attendees.append(model.Attendee(address, name, status))
            else:
                hidden += 1
        status = obj.get("status")
        places = obj.get("locations")
        location = "; ".join(
            _one_line(p.get("name"))
            for p in (places if isinstance(places, dict) else {}).values()
            if isinstance(p, dict) and _one_line(p.get("name"))
        )
        description = obj.get("description")
        inside = sorted(_calendar_ids(obj))
        return model.Event(
            id=event_id,
            calendar_id=inside[0] if inside else "",
            subject=_one_line(obj.get("title")),
            start=start,
            end=end,
            all_day=all_day,
            location=location[:_ONE_LINE],
            body=text_clean.block(description)[0],
            organizer=organizer,
            attendees=tuple(attendees),
            my_status=my_status,
            status=status if status in _STATUS else "confirmed",
            recurring=bool(obj.get("baseEventId") or obj.get("recurrenceId")) or _repeats(obj),
            transparent=obj.get("freeBusyStatus") == "free",
            resources=tuple(resources),
            hidden_attendees=hidden,
            organizer_unclear=organizer_unclear,
        )

    def availability(
        self, addresses: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, datetime]]]:
        """The busy times of other people on this server, by address, when it
        shares them (`principals:availability`, with the `principals`
        directory to look them up); an address it cannot answer for is left
        out. Times only."""
        account = self.session.account_for(AVAILABILITY)
        capabilities = self.session.capabilities
        if (
            not addresses
            or AVAILABILITY not in capabilities
            or PRINCIPALS not in capabilities
            or account is None
        ):
            return {}
        using = [CORE, PRINCIPALS, AVAILABILITY]
        directory = self.session.account_for(PRINCIPALS) or account
        lookups = [
            (
                "Principal/query",
                {"accountId": directory, "filter": {"calendarAddress": f"mailto:{a}"}},
            )
            for a in addresses
        ]
        try:
            answers = [a for n, a in self._call(lookups, using) if n == "Principal/query"]
        except MethodError:
            return {}
        if len(answers) != len(lookups):
            return {}
        candidates: dict[str, str] = {}
        for address, answer in zip(addresses, answers, strict=True):
            ids = answer.get("ids")
            if isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str):
                candidates[address] = ids[0]
        if not candidates:
            return {}
        # Each principal must be the person asked about, by its own record.
        try:
            [(_, records)] = [
                (n, a)
                for n, a in self._call(
                    [
                        (
                            "Principal/get",
                            {
                                "accountId": directory,
                                "ids": sorted(set(candidates.values())),
                                "properties": ["id", "email", "sendTo"],
                            },
                        )
                    ],
                    using,
                )
                if n == "Principal/get"
            ]
        except (MethodError, ValueError):
            return {}
        known: dict[str, set[str]] = {}
        for record in records.get("list") or []:
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                email = record.get("email")
                send_to = record.get("sendTo")
                known[record["id"]] = {
                    email.strip().lower() if isinstance(email, str) else "",
                    _mailto(send_to.get("imip")) if isinstance(send_to, dict) else "",
                } - {""}
        principals = {a: p for a, p in candidates.items() if a in known.get(p, set())}
        size = _max_span(self.session, account, AVAILABILITY, "maxAvailabilityDuration")
        asked: list[str] = []
        calls: list[tuple[str, dict[str, Any]]] = []
        for address, principal in principals.items():
            for since, until in _windows(start, end, size):
                asked.append(address)
                arguments = {
                    "accountId": account,
                    "id": principal,
                    "utcStart": _stamp(since),
                    "utcEnd": _stamp(until),
                }
                calls.append(("Principal/getAvailability", arguments))
        if not calls:
            return {}
        try:
            answers = [a for n, a in self._call(calls, using) if n == "Principal/getAvailability"]
        except MethodError:
            return {}
        if len(answers) != len(calls):
            return {}
        busy: dict[str, list[tuple[datetime, datetime]]] = {}
        for address, answer in zip(asked, answers, strict=True):
            blocks = busy.setdefault(address, [])
            for period in answer.get("list") or []:
                if not isinstance(period, dict) or period.get("busyStatus") == "free":
                    continue
                begin, finish = _utc(period.get("utcStart")), _utc(period.get("utcEnd"))
                if begin is not None and finish is not None:
                    blocks.append((begin, finish))
        return busy

    # --- writing ------------------------------------------------------------------------

    def _writable(self, calendar_id: str | None) -> dict[str, Any]:
        if calendar_id:
            [found] = self._pick(calendar_id)
            if not _may_write(found):
                raise MailError(READ_ONLY)
            return found
        writable = [c for c in self._subscribed() if _may_write(c)]
        default = next((c for c in writable if c.get("isDefault") is True), None)
        if default is not None:
            return default
        if writable:
            return writable[0]
        raise MailError("None of your calendars may be written to by this mailbox.")

    def _organizer(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """This mailbox as the owner participant, and the event's organizer
        fields: its sender address, which must be one of the account's
        calendar addresses when the server names them."""
        address = self.account.from_address.lower()
        known = self._identity_addresses()
        if known and address not in known:
            raise MailError(
                f"The sender address {address} is not a calendar address of this "
                "account on the calendar server ("
                + ", ".join(sorted(known))
                + "), so it cannot invite people from it. Use one of those as the "
                "sender address of the login."
            )
        uri = f"mailto:{address}"
        owner: dict[str, Any] = {
            "@type": "Participant",
            "roles": {"owner": True},
            "calendarAddress": uri,
            "sendTo": {"imip": uri},
        }
        name = _NAME_BAD.sub("", self.account.from_name).strip()[:200]
        if name:
            owner["name"] = name
        return owner, {"organizerCalendarAddress": uri, "replyTo": {"imip": uri}}

    def _set(self, arguments: dict[str, Any], version: str | None = None) -> dict[str, Any]:
        """`CalendarEvent/set`, letting the server schedule; with `version`,
        only if nothing changed since it was read."""
        request = {"accountId": self.account_id, "sendSchedulingMessages": True, **arguments}
        if version is not None:
            request["ifInState"] = version
        try:
            answers = self._call([("CalendarEvent/set", request)])
        except MethodError as exc:
            if exc.kind == "stateMismatch":
                raise MailError(CHANGED) from None
            raise
        for name, answer in answers:
            if name == "CalendarEvent/set":
                return answer
        raise MailError("The JMAP server did not answer CalendarEvent/set.")

    def _result(
        self, event_id: str, status: str, notes: list[str], *, reaches: bool
    ) -> dict[str, Any]:
        """A write's answer: the event read back. The server sends the
        scheduling messages (`sendSchedulingMessages`) whenever the write
        reaches someone."""
        event = self._read(event_id)[0]
        return {
            "id": event_id,
            "status": status,
            "invitations_sent": reaches,
            "event": event.as_result(self.zone),
            "notes": notes,
        }

    def create(self, draft: model.NewEvent) -> dict[str, Any]:
        target = self._writable(draft.calendar_id)
        domain = self.account.from_address.rpartition("@")[2].lower()
        event: dict[str, Any] = {
            "@type": "Event",
            "uid": f"{uuid.uuid4()}@{domain}",
            "calendarIds": {target["id"]: True},
            "title": _line(draft.subject),
            **{k: v for k, v in _when(draft.start, draft.end, self.zone).items() if v is not None},
            "status": "confirmed",
            "sequence": 0,
        }
        if draft.location:
            event["locations"] = {"loc1": _location(draft.location)}
        if draft.body:
            event["description"] = _block(draft.body)
        if draft.attendees:
            owner, fields = self._organizer()
            event.update(fields)
            event["participants"] = {
                "owner": owner,
                **{f"attendee{n}": _invitee(a) for n, a in enumerate(draft.attendees, 1)},
            }
        answer = self._set({"create": {"event": event}})
        created = answer.get("created")
        entry = created.get("event") if isinstance(created, dict) else None
        event_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(event_id, str) or not _ID.fullmatch(event_id):
            _refused(answer.get("notCreated"), "event")
            raise MailError("The JMAP server did not create the event.")
        return self._result(event_id, "created", [], reaches=bool(draft.attendees))

    def _for_write(
        self, event_id: str, version: str, *, respond: bool = False
    ) -> tuple[model.Event, dict[str, Any]]:
        """The event to change and its JSCalendar object, read again: refused
        for an occurrence, a recurring event (unless answering), a change
        since `version`, and a calendar this mailbox may not write to."""
        event, state, obj = self._read(event_id)
        base = obj.get("baseEventId")
        if base:
            if respond:
                series = base if isinstance(base, str) and _ID.fullmatch(base) else "of the series"
                raise MailError(
                    "An answer applies to the whole series of a recurring invitation: call "
                    f"again with the series id `{series}` and the series' first start "
                    "(calendar_get_event shows it)."
                )
            raise MailError(model.RECURRING)
        if not respond and event.recurring:
            raise MailError(model.RECURRING)
        if not state or state != version:
            raise MailError(CHANGED)
        named = {
            "calendarAddress": obj.get("organizerCalendarAddress"),
            "sendTo": obj.get("replyTo"),
        }
        if _conflicting(named):
            raise MailError(
                "This event names two different organizers ("
                + " and ".join(sorted(_forms(named)))[:300]
                + "); change or answer it in your calendar app."
            )
        inside = [c for c in self._all_calendars() if c["id"] in _calendar_ids(obj)]
        if not inside or not all(
            _may_write(c) or (respond and _rights(c).get("mayRSVP") is True) for c in inside
        ):
            raise MailError(READ_ONLY)
        return event, obj

    def _update(self, event_id: str, version: str, patch: dict[str, Any]) -> None:
        answer = self._set({"update": {event_id: patch}}, version)
        updated = answer.get("updated")
        if not isinstance(updated, dict) or event_id not in updated:
            _refused(answer.get("notUpdated"), event_id)
            raise MailError("The JMAP server did not change the event.")

    def update(self, event_id: str, version: str, change: model.EventChange) -> dict[str, Any]:
        if change.comment:
            raise MailError(NO_COMMENT)
        event, obj = self._for_write(event_id, version)
        own = self.own_addresses()
        if event.organizer and event.organizer not in own:
            raise MailError(model.NOT_ORGANIZER)
        moved = not (_same_time(event.start, change.start) and _same_time(event.end, change.end))
        patch: dict[str, Any] = {
            "title": _line(change.subject),
            **_when(change.start, change.end, self.zone),
            "sequence": _sequence(obj) + 1,
        }
        if change.location is not None:
            patch["locations"] = {"loc1": _location(change.location)} if change.location else None
        if change.body is not None:
            patch["description"] = _block(change.body)
        people, removed = _participants(obj, change.attendees, own, moved, event.organizer)
        if change.attendees and not event.organizer:
            owner, fields = self._organizer()
            patch.update(fields)
            if not any(_is_owner(p) for p in people.values()):
                people = {"owner": owner, **people}
        patch["participants"] = people or None
        self._update(event_id, version, patch)
        reaches = bool(change.attendees) or removed
        return self._result(event_id, "updated", [], reaches=reaches)

    def cancel(self, event_id: str, version: str, comment: str) -> dict[str, Any]:
        if comment:
            raise MailError(NO_COMMENT)
        event, obj = self._for_write(event_id, version)
        own = self.own_addresses()
        if event.organizer and event.organizer not in own:
            raise MailError(model.NOT_ORGANIZER)
        # Never a destroy: the cancelled event stays, and the server tells
        # the attendees.
        self._update(event_id, version, {"status": "cancelled", "sequence": _sequence(obj) + 1})
        reaches = any(a.email not in own for a in event.attendees)
        return self._result(event_id, "cancelled", [], reaches=reaches)

    def respond(self, event_id: str, version: str, response: str, comment: str) -> dict[str, Any]:
        answer = model.RESPONSES.get(response)
        if answer is None:
            raise MailError("`response` must be accept, decline or tentative.")
        if comment:
            # Stalwart (v1.2.3) does not carry `participationComment` into
            # the REPLY it sends, so a comment would be lost.
            raise MailError(NO_COMMENT)
        event, obj = self._for_write(event_id, version, respond=True)
        mine = self._identity_addresses() or self.account.own_addresses
        people = obj.get("participants")
        ours = [
            key
            for key, person in (people if isinstance(people, dict) else {}).items()
            if isinstance(key, str) and isinstance(person, dict) and _address(person) in mine
        ]
        if not ours:
            raise MailError("You are not invited to this event: no attendee is this mailbox.")
        patch = {
            f"participants/{_pointer(key)}/participationStatus": answer.lower() for key in ours
        }
        self._update(event_id, version, patch)
        notes: list[str] = []
        if _repeats(obj):
            notes.append("This is a recurring invitation: your answer applies to the whole series.")
        own = self.own_addresses()
        reaches = bool(event.organizer and event.organizer not in own)
        return self._result(event_id, response, notes, reaches=reaches)


# --- helpers ---------------------------------------------------------------------------


def _refused(errors: Any, key: str) -> None:
    """Raise the SetError the server gave for `key`, if it gave one."""
    error = errors.get(key) if isinstance(errors, dict) else None
    kind = error.get("type") if isinstance(error, dict) else None
    if kind == "notFound":
        raise MailError(NOT_FOUND)
    if kind == "forbidden":
        raise MailError(READ_ONLY)
    if kind == "stateMismatch":
        raise MailError(CHANGED)
    if kind is not None:
        shown = kind if isinstance(kind, str) and _KIND.fullmatch(kind) else "unknown"
        raise MailError(f"The calendar server refused the event: {shown}.")


def _rights(found: Mapping[str, Any]) -> Mapping[str, Any]:
    rights = found.get("myRights")
    return rights if isinstance(rights, Mapping) else {}


def _may_write(found: Mapping[str, Any]) -> bool:
    rights = _rights(found)
    return rights.get("mayWriteAll") is True or rights.get("mayWriteOwn") is True


def _calendar_ids(obj: Mapping[str, Any]) -> set[str]:
    ids = obj.get("calendarIds")
    if not isinstance(ids, dict):
        return set()
    return {k for k, v in ids.items() if isinstance(k, str) and v is True}


def _repeats(obj: Mapping[str, Any]) -> bool:
    return any(obj.get(key) for key in _RECURRENCE)


def _sequence(obj: Mapping[str, Any]) -> int:
    value = obj.get("sequence")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _mailto(value: Any) -> str:
    """The address of a `mailto:` URI, lower-cased, when it is a plain mail
    address (`mailbox.is_plain_address`); "" otherwise."""
    if not isinstance(value, str) or value[:7].lower() != "mailto:":
        return ""
    # Checked before lower-casing: some non-ASCII letters (the Kelvin sign)
    # lower-case to ASCII ones.
    address = value[7:].strip()
    return address.lower() if is_plain_address(address) else ""


def _bad_mailto(value: Any) -> bool:
    """Whether `value` is a `mailto:` URI whose address is not a plain one."""
    return isinstance(value, str) and value[:7].lower() == "mailto:" and not _mailto(value)


def _unclear(person: Mapping[str, Any]) -> bool:
    """Whether one of a participant's addresses is a `mailto:` that is not a
    plain mail address: shown nowhere, it counts as hidden."""
    send_to = person.get("sendTo")
    return _bad_mailto(person.get("calendarAddress")) or (
        isinstance(send_to, dict) and _bad_mailto(send_to.get("imip"))
    )


def _forms(person: Mapping[str, Any]) -> set[str]:
    """Every address a participant (or identity) is reached at:
    `calendarAddress` and `sendTo.imip`, a `mailto:` as its address."""
    send_to = person.get("sendTo")
    values = [
        person.get("calendarAddress"),
        send_to.get("imip") if isinstance(send_to, dict) else None,
    ]
    return {
        _mailto(v) or " ".join(v.split()).lower()
        for v in values
        if isinstance(v, str) and v.strip()
    }


def _conflicting(person: Mapping[str, Any]) -> bool:
    """Whether its address forms disagree, so which one a server writes to is unclear."""
    return len(_forms(person)) > 1


def _address(person: Mapping[str, Any]) -> str:
    """A participant's (or identity's) mail address: `calendarAddress`, else
    `sendTo.imip`; "" when it has none, or when the two disagree."""
    if _conflicting(person):
        return ""
    found = _mailto(person.get("calendarAddress"))
    if found:
        return found
    send_to = person.get("sendTo")
    return _mailto(send_to.get("imip")) if isinstance(send_to, dict) else ""


def _attending(person: Mapping[str, Any]) -> bool:
    """Whether a participant attends (no roles means attendee, RFC 8984)."""
    roles = person.get("roles")
    if not isinstance(roles, dict) or not roles:
        return True
    return any(roles.get(role) is True for role in _ATTENDING)


def _is_owner(person: Any) -> bool:
    roles = person.get("roles") if isinstance(person, dict) else None
    return isinstance(roles, dict) and roles.get("owner") is True


def _organizer_unclear(obj: Mapping[str, Any]) -> bool:
    """Whether the organizer is given as a `mailto:` that is not a plain mail
    address (in `organizerCalendarAddress`, `replyTo`, or an owner participant)."""
    reply_to = obj.get("replyTo")
    people = obj.get("participants")
    return (
        _bad_mailto(obj.get("organizerCalendarAddress"))
        or (isinstance(reply_to, dict) and _bad_mailto(reply_to.get("imip")))
        or (
            isinstance(people, dict)
            and any(isinstance(p, dict) and _is_owner(p) and _unclear(p) for p in people.values())
        )
    )


def _organizer_of(obj: Mapping[str, Any]) -> str:
    found = _mailto(obj.get("organizerCalendarAddress"))
    reply_to = obj.get("replyTo")
    if not found and isinstance(reply_to, dict):
        found = _mailto(reply_to.get("imip"))
    people = obj.get("participants")
    if not found and isinstance(people, dict):
        found = next((_address(p) for p in people.values() if _is_owner(p) and _address(p)), "")
    return found


def _label(person: Mapping[str, Any]) -> str:
    """How a participant without a mail address is shown: its name, else its address."""
    name = _one_line(person.get("name"))
    if name:
        return name
    address = person.get("calendarAddress")
    if not isinstance(address, str):
        send_to = person.get("sendTo")
        values = (
            [v for v in send_to.values() if isinstance(v, str)] if isinstance(send_to, dict) else []
        )
        address = values[0] if values else ""
    return _one_line(address) or "(unnamed)"


def _participants(
    obj: Mapping[str, Any], wanted: Sequence[str], own: set[str], moved: bool, organizer: str
) -> tuple[dict[str, Any], bool]:
    """The participants after an update, and whether anyone was removed.
    Kept as they are: this mailbox, the organizer as such and every
    participant without a mail address (rooms, resources). Every other mail
    participant is an attendee, whatever its roles (as it is shown): kept
    when still wanted (asked again when the time moved), else removed. New
    ones are added."""
    current = obj.get("participants")
    out: dict[str, Any] = {}
    present: set[str] = set()
    removed = False
    for key, person in (current if isinstance(current, dict) else {}).items():
        address = _address(person) if isinstance(person, dict) else ""
        if not address or address in own or (address == organizer and not _attending(person)):
            out[key] = person
        elif address in wanted and address not in present:
            if moved:
                person = {**person, "participationStatus": "needs-action", "expectReply": True}
            out[key] = person
            present.add(address)
        else:
            removed = True
    for address in wanted:
        if address not in present:
            out[f"oc8-{uuid.uuid4().hex[:12]}"] = _invitee(address)
    return out, removed


def _invitee(address: str) -> dict[str, Any]:
    uri = f"mailto:{address}"
    return {
        "@type": "Participant",
        "roles": {"attendee": True},
        "expectReply": True,
        "participationStatus": "needs-action",
        "calendarAddress": uri,
        "sendTo": {"imip": uri},
    }


def _location(name: str) -> dict[str, Any]:
    return {"@type": "Location", "name": _line(name)}


def _pointer(key: str) -> str:
    """`key` as one segment of a JMAP patch path (RFC 6901)."""
    return key.replace("~", "~0").replace("/", "~1")


def _one_line(value: Any) -> str:
    """The server's text as one clean line (`text_clean.line`), cut at `_ONE_LINE`."""
    return text_clean.line(value, _ONE_LINE)


def _line(text: str) -> str:
    """One line: control characters and line breaks become spaces."""
    return " ".join(_LINE_BREAKS.sub(" ", text).split())


def _block(text: str) -> str:
    """Text with line breaks (as `\\n`), without other control characters."""
    return _BLOCK_CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def _local(value: Any) -> datetime | None:
    """A JSCalendar LocalDateTime (no offset)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is None else None


def _utc(value: Any) -> datetime | None:
    """A UTCDateTime (`…Z`)."""
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_time(a: datetime | date, b: datetime | date) -> bool:
    if isinstance(a, datetime) != isinstance(b, datetime):
        return False
    return a == b


def _span(delta: timedelta) -> str:
    """An exact duration in hours, minutes and seconds (`PT1H30M`)."""
    seconds = max(0, int(delta.total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    out = (f"{hours}H" if hours else "") + (f"{minutes}M" if minutes else "")
    out += f"{seconds}S" if seconds else ""
    return f"PT{out or '0S'}"


def _when(start: datetime | date, end: datetime | date, zone: tzinfo) -> dict[str, Any]:
    """`start` (a LocalDateTime), `timeZone`, `duration` and `showWithoutTime`
    of an event: a time in its IANA zone (the call's, else the login's), or
    a floating all-day date."""
    if isinstance(start, datetime) and isinstance(end, datetime):
        where = start.tzinfo if isinstance(start.tzinfo, ZoneInfo) else zone
        return {
            "start": start.astimezone(where).strftime(_LOCAL),
            "timeZone": model.zone_name(where),
            "duration": _span(end - start),
            "showWithoutTime": False,
        }
    first = start.date() if isinstance(start, datetime) else start
    last = end.date() if isinstance(end, datetime) else end
    return {
        "start": f"{first.isoformat()}T00:00:00",
        "timeZone": None,
        "duration": f"P{max(1, (last - first).days)}D",
        "showWithoutTime": True,
    }


def _find(answer: Mapping[str, Any], event_id: str) -> dict[str, Any] | None:
    return next(
        (o for o in answer.get("list") or [] if isinstance(o, dict) and o.get("id") == event_id),
        None,
    )


def _windows(
    start: datetime, end: datetime, size: timedelta | None
) -> list[tuple[datetime, datetime]]:
    """[start, end) in consecutive windows of at most `size` (the server's
    limit, but at least `MIN_WINDOW`), and at most `MAX_WINDOWS` of them."""
    if size is None or end - start <= size:
        return [(start, end)]
    size = max(size, MIN_WINDOW)
    if math.ceil((end - start) / size) > MAX_WINDOWS:
        raise MailError(
            f"The calendar server answers for at most {size.days} day(s) at a time, so "
            f"{start.isoformat()} to {end.isoformat()} would take more than "
            f"{MAX_WINDOWS} requests; ask for a shorter range."
        )
    out: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        out.append((cursor, min(cursor + size, end)))
        cursor = out[-1][1]
    return out
