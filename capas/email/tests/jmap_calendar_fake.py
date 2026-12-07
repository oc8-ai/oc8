"""A fake JMAP Calendars server: `FakeJmap` (conftest.py) plus the calendars
capability and its methods, shaped as Stalwart v1.2.3 answers them.

* `Calendar/get` from `calendars`; `ParticipantIdentity/get` from
  `participant_identities`.
* `CalendarEvent/query` filters by `inCalendar`, `after`, `before` and `text`
  (UTC), sorts by start, and with `expandRecurrences` returns the daily
  occurrences of an event with a `recurrenceRule` (synthetic ids, with
  `baseEventId`); a range longer than `max_expand` days is refused with
  `expandDurationTooLarge`, as Stalwart does.
* `CalendarEvent/get` adds `utcStart`/`utcEnd`; `CalendarEvent/set` creates,
  patches (JSON-pointer paths) and destroys, checks `ifInState`, and moves the
  state `cs<n>` on every change. `race` bumps the state just before a `/set`
  is checked, as another client writing between read and write would.
* `Principal/query` (filter `calendarAddress`) and
  `Principal/getAvailability` from `principals`.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .conftest import FakeHttps, FakeJmap, JmapMethodError

CALENDARS = "urn:ietf:params:jmap:calendars"
PRINCIPALS = "urn:ietf:params:jmap:principals"
AVAILABILITY = "urn:ietf:params:jmap:principals:availability"
ME = "agent@example.test"
RIGHTS = {"mayReadItems": True, "mayWriteAll": True, "mayWriteOwn": True, "mayRSVP": True}
READ_ONLY = {"mayReadItems": True, "mayWriteAll": False, "mayWriteOwn": False, "mayRSVP": False}


def _duration(value: str) -> timedelta:
    """Days, hours and minutes of an ISO duration (enough for the fake)."""
    days = hours = minutes = 0
    number = ""
    for char in value.lstrip("P").replace("T", ""):
        if char.isdigit():
            number += char
            continue
        amount, number = int(number or 0), ""
        if char == "W":
            days += 7 * amount
        elif char == "D":
            days += amount
        elif char == "H":
            hours += amount
        elif char == "M":
            minutes += amount
    return timedelta(days=days, hours=hours, minutes=minutes)


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def participant(
    address: str,
    *,
    status: str = "needs-action",
    roles: dict[str, bool] | None = None,
    name: str = "",
    bis: bool = True,
) -> dict[str, Any]:
    """A participant with a mail address, as Stalwart writes one
    (`calendarAddress`), or as RFC 8984 does (`sendTo.imip`) with `bis=False`."""
    out: dict[str, Any] = {"@type": "Participant", "participationStatus": status}
    if bis:
        out["calendarAddress"] = f"mailto:{address}"
    else:
        out["sendTo"] = {"imip": f"mailto:{address}"}
    if roles is not None:
        out["roles"] = roles
    if name:
        out["name"] = name
    return out


def meeting(**overrides: Any) -> dict[str, Any]:
    """An event organized by this mailbox with bob and carol invited and a room."""
    event: dict[str, Any] = {
        "@type": "Event",
        "uid": "m-1@example.test",
        "calendarIds": {"C1": True},
        "title": "Kickoff",
        "start": "2026-12-10T10:00:00",
        "timeZone": "Europe/Berlin",
        "duration": "PT1H",
        "status": "confirmed",
        "sequence": 2,
        "organizerCalendarAddress": f"mailto:{ME}",
        "participants": {
            "me": participant(ME, status="accepted", roles={"owner": True, "attendee": True}),
            "bob": participant("bob@example.test", status="accepted", name="Bob"),
            "carol": participant("carol@example.test", bis=False),
            "room": {
                "@type": "Participant",
                "kind": "location",
                "name": "Room 1",
                "roles": {"attendee": True},
                "sendTo": {"other": "urn:uuid:room-1"},
            },
        },
    }
    event.update(overrides)
    return event


def invitation(**overrides: Any) -> dict[str, Any]:
    """An invitation from bob to this mailbox (and carol)."""
    event: dict[str, Any] = {
        "@type": "Event",
        "uid": "i-1@example.test",
        "calendarIds": {"C1": True},
        "title": "Budget review",
        "start": "2026-12-11T13:00:00",
        "timeZone": "Etc/UTC",
        "duration": "PT1H",
        "organizerCalendarAddress": "mailto:bob@example.test",
        "participants": {
            "o": participant("bob@example.test", status="accepted", roles={"owner": True}),
            "p-me": participant(ME, roles={"attendee": True}),
            "p-carol": participant("carol@example.test", roles={"attendee": True}),
        },
    }
    event.update(overrides)
    return event


class FakeJmapCalendar(FakeJmap):
    def __init__(self, server: FakeHttps, *, availability: bool = True) -> None:
        super().__init__(server)
        self.max_expand = 365
        session = self.session
        session["capabilities"][CALENDARS] = {}
        account = session["accounts"]["A1"]["accountCapabilities"]
        account[CALENDARS] = {"maxExpandedQueryDuration": "P52W1D"}
        session["primaryAccounts"][CALENDARS] = "A1"
        if availability:
            session["capabilities"][PRINCIPALS] = {}
            session["capabilities"][AVAILABILITY] = {}
            account[PRINCIPALS] = {}
            account[AVAILABILITY] = {"maxAvailabilityDuration": "P52W1D"}
            session["primaryAccounts"][PRINCIPALS] = "A1"
            session["primaryAccounts"][AVAILABILITY] = "A1"
        self.calendars: list[dict[str, Any]] = [
            {"id": "C1", "name": "Personal", "color": "#3a87ad", "isSubscribed": True,
             "isDefault": True, "myRights": dict(RIGHTS)},
            {"id": "C2", "name": "Holidays", "color": None, "isSubscribed": True,
             "myRights": dict(READ_ONLY)},
            {"id": "C3", "name": "Old", "color": None, "isSubscribed": False,
             "myRights": dict(RIGHTS)},
        ]  # fmt: skip
        self.participant_identities: list[dict[str, Any]] = [
            {"id": "PI1", "name": "Agent", "calendarAddress": f"mailto:{ME}"},
        ]
        self.events: dict[str, dict[str, Any]] = {}
        self.cal_changes = 0
        self.race = False
        #: principal id -> (calendar address, busy periods as (utcStart, utcEnd)).
        self.principals: dict[str, tuple[str, list[tuple[str, str]]]] = {}
        #: principal id -> the email `Principal/get` gives instead of its own.
        self.principal_emails: dict[str, str] = {}

    def set_max_expand(self, days: int) -> None:
        self.max_expand = days
        caps = self.session["accounts"]["A1"]["accountCapabilities"][CALENDARS]
        caps["maxExpandedQueryDuration"] = f"P{days}D"

    @property
    def cal_state(self) -> str:
        return f"cs{self.cal_changes}"

    def put(self, event_id: str, event: dict[str, Any]) -> dict[str, Any]:
        self.events[event_id] = copy.deepcopy(event)
        self.cal_changes += 1
        return self.events[event_id]

    def sets(self) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == "CalendarEvent/set"]

    def queries(self) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == "CalendarEvent/query"]

    # --- times ---

    def _span(self, event: dict[str, Any]) -> tuple[datetime, datetime]:
        local = datetime.fromisoformat(event["start"])
        zone = ZoneInfo(event.get("timeZone") or "Etc/UTC")
        start = local.replace(tzinfo=UTC if event.get("showWithoutTime") else zone)
        return start.astimezone(UTC), start.astimezone(UTC) + _duration(
            event.get("duration", "PT0S")
        )

    def _shown(self, event_id: str, event: dict[str, Any]) -> dict[str, Any]:
        start, end = self._span(event)
        return {**copy.deepcopy(event), "id": event_id, "utcStart": _stamp(start),
                "utcEnd": _stamp(end)}  # fmt: skip

    def _instances(self, expand: bool) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for event_id, event in self.events.items():
            rule = event.get("recurrenceRule")
            if not expand or not rule:
                out[event_id] = self._shown(event_id, event)
                continue
            first = datetime.fromisoformat(event["start"])
            for n in range(int(rule.get("count", 3))):
                local = (first + timedelta(days=n)).isoformat()
                one = {k: v for k, v in event.items() if k != "recurrenceRule"}
                one.update(start=local, recurrenceId=local, baseEventId=event_id)
                out[f"{event_id}x{n}"] = self._shown(f"{event_id}x{n}", one)
        return out

    # --- methods ---

    def _Calendar_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": "A1", "state": "k1", "list": self.calendars, "notFound": []}

    def _ParticipantIdentity_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": "A1", "state": "n", "list": self.participant_identities,
                "notFound": []}  # fmt: skip

    def _CalendarEvent_query(self, args: dict[str, Any]) -> dict[str, Any]:
        cond = args.get("filter") or {}
        if "inCalendars" in cond:
            raise JmapMethodError("unsupportedFilter")
        after, before = _utc(cond["after"]), _utc(cond["before"])
        expand = bool(args.get("expandRecurrences"))
        if expand and before - after > timedelta(days=self.max_expand):
            raise JmapMethodError("expandDurationTooLarge")
        found = []
        for event_id, event in self._instances(expand).items():
            start, end = _utc(event["utcStart"]), _utc(event["utcEnd"])
            if "inCalendar" in cond and not event["calendarIds"].get(cond["inCalendar"]):
                continue
            if not (start < before and (end > after or (end == start and start >= after))):
                continue
            text = cond.get("text", "").lower()
            if text and text not in event.get("title", "").lower():
                continue
            found.append((start, event_id))
        found.sort()
        ids = [event_id for _, event_id in found]
        total = len(ids)
        if args.get("limit"):
            ids = ids[: args["limit"]]
        out = {"accountId": "A1", "ids": ids, "position": 0, "queryState": self.cal_state}
        if args.get("calculateTotal"):
            out["total"] = total
        return out

    def _CalendarEvent_get(self, args: dict[str, Any]) -> dict[str, Any]:
        everything = self._instances(True) | self._instances(False)
        props = args.get("properties")
        if props and "recurrenceOverrides" in props and {"utcStart", "utcEnd"} & set(props):
            raise JmapMethodError("invalidArguments")
        found, missing = [], []
        for event_id in args["ids"]:
            event = everything.get(event_id)
            if event is None:
                missing.append(event_id)
                continue
            found.append({k: v for k, v in event.items() if not props or k in props or k == "id"})
        return {"accountId": "A1", "state": self.cal_state, "list": found, "notFound": missing}

    def _CalendarEvent_set(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.race:
            self.cal_changes += 1
        old = self.cal_state
        if "ifInState" in args and args["ifInState"] != old:
            raise JmapMethodError("stateMismatch")
        out: dict[str, Any] = {"accountId": "A1", "oldState": old}
        refused = self.refuse.get("CalendarEvent/set")
        for creation_id, event in (args.get("create") or {}).items():
            if refused:
                out.setdefault("notCreated", {})[creation_id] = {"type": refused}
                continue
            event_id = f"E{len(self.events) + 1}"
            self.put(event_id, event)
            out.setdefault("created", {})[creation_id] = {"id": event_id}
        for event_id, patch in (args.get("update") or {}).items():
            if event_id not in self.events:
                out.setdefault("notUpdated", {})[event_id] = {"type": "notFound"}
                continue
            if refused:
                out.setdefault("notUpdated", {})[event_id] = {"type": refused}
                continue
            event = copy.deepcopy(self.events[event_id])
            for path, value in patch.items():
                keys = [k.replace("~1", "/").replace("~0", "~") for k in path.split("/")]
                target = event
                for key in keys[:-1]:
                    target = target.setdefault(key, {})
                if value is None:
                    target.pop(keys[-1], None)
                else:
                    target[keys[-1]] = value
            self.put(event_id, event)
            out.setdefault("updated", {})[event_id] = None
        for event_id in args.get("destroy") or []:
            self.events.pop(event_id, None)
            self.cal_changes += 1
            out.setdefault("destroyed", []).append(event_id)
        out["newState"] = self.cal_state
        return out

    def _Principal_query(self, args: dict[str, Any]) -> dict[str, Any]:
        address = (args.get("filter") or {}).get("calendarAddress")
        ids = [p for p, (a, _) in self.principals.items() if a == address]
        return {"accountId": "A1", "ids": ids, "position": 0, "queryState": "p"}

    def _Principal_get(self, args: dict[str, Any]) -> dict[str, Any]:
        found = [
            {"id": p, "type": "individual",
             "email": self.principal_emails.get(p, self.principals[p][0].removeprefix("mailto:"))}
            for p in args.get("ids") or []
            if p in self.principals
        ]  # fmt: skip
        return {"accountId": "A1", "state": "p", "list": found, "notFound": []}

    def _Principal_getAvailability(self, args: dict[str, Any]) -> dict[str, Any]:
        if args["id"] not in self.principals:
            raise JmapMethodError("notFound")
        since, until = _utc(args["utcStart"]), _utc(args["utcEnd"])
        busy = [
            {"utcStart": s, "utcEnd": e, "busyStatus": "confirmed", "event": None}
            for s, e in self.principals[args["id"]][1]
            if _utc(s) < until and _utc(e) > since
        ]
        return {"list": busy}
