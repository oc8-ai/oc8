"""The appointments of a member's own calendar.

Graph sends each one of a series, but may say of it only when it is; the rest is in the
series itself. That a series was renamed, moved or removed may be said of the series alone.
Then those of its appointments that are no more are not named, so the calendar is read anew:
once an hour at most, and until then what there is now is added."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any, Final
from urllib.parse import quote
from zoneinfo import ZoneInfo

from oc8.oauth.http import get_client
from oc8.world.own.contract import (
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    ResyncRequired,
    ScopeMissing,
    Window,
    days,
)
from own.graph import (
    GRAPH,
    Answered,
    Graph,
    GraphFailed,
    NotThere,
    TooLong,
    Unreadable,
    iso,
    moment,
    participant,
    participants,
    text,
    web,
)

logger = logging.getLogger(__name__)

_ABOUT: Final = (
    "subject",
    "start",
    "end",
    "originalStartTimeZone",
    "originalEndTimeZone",
    "isAllDay",
    "isCancelled",
    "location",
    "organizer",
    "attendees",
    "webLink",
)
_KEEP: Final = ("id", "@removed", "type", "seriesMasterId", *_ABOUT)
_SELECT: Final = {"$select": ",".join(("id", "type", "seriesMasterId", *_ABOUT))}
#: The texts of the appointments come along, so not too many at once.
PAGE_SIZE: Final = 50
_IN_UTC: Final = 'outlook.timezone="UTC"'
_UTC: Final = frozenset({"utc", "etc/utc", "etc/gmt", "tzone://microsoft/utc"})
#: Pages of one series. The window has room for one a day.
_MOST_PAGES: Final = 20
_ANEW_AFTER: Final = dt.timedelta(hours=1)
#: Hours from a midnight in UTC to one that is surely on that day there, as the zone is
#: called. Twelve do for all others.
_BEYOND: Final = {
    **dict.fromkeys(
        (
            "Chatham Islands Standard Time",
            "Fiji Standard Time",
            "Line Islands Standard Time",
            "New Zealand Standard Time",
            "Samoa Standard Time",
            "Tonga Standard Time",
            "UTC+13",
        ),
        14,
    ),
    "Dateline Standard Time": 0,
}


class Calendar:
    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        async with get_client() as client:
            reading = _Reading(
                Graph(client, login.fields.get("access_token", "")), window, token or {}
            )
            link = token["link"] if token else f"{GRAPH}/me/calendarView/delta"
            between = {"startDateTime": iso(window.since), "endDateTime": iso(window.until)}
            params = None if token else between
            first = token is None or token.get("first") is True
            while True:
                how: Any = {"size": PAGE_SIZE, "prefer": (_IN_UTC,)}
                if params is None:
                    page = await reading.graph.follow(link, _KEEP, **how)
                else:
                    page = await reading.graph.page(link, _KEEP, params, **how)
                for entry in await reading.entries(page.items, first=first):
                    yield entry
                if page.link is None:
                    raise GraphFailed("no link to go on from")
                link, params = page.link, None
                first_goes_on = first and not page.up_to_date
                yield OwnToken({"link": link, "first": first_goes_on, **reading.known})
                if page.up_to_date:
                    return


class _Reading:
    def __init__(self, graph: Graph, window: Window, known: Mapping[str, Any]) -> None:
        self.graph, self.window = graph, window
        self._series: dict[str, dict[str, Any]] = {}
        #: When all was read, by the window, the series there are, and whether one changed.
        self._began = moment(known.get("began") or iso(window.since))
        self._there = set(known.get("series") or ())
        self._is_stale = known.get("stale") is True
        if self._is_stale:
            self._begin_anew()

    @property
    def known(self) -> dict[str, Any]:
        series = sorted(self._there)
        return {"began": iso(self._began), "series": series, "stale": self._is_stale}

    def _begin_anew(self) -> None:
        if self.window.since - self._began >= _ANEW_AFTER:
            raise ResyncRequired
        self._is_stale = True

    async def entries(
        self, items: list[dict[str, Any]], *, first: bool
    ) -> list[OwnChange | OwnGone]:
        """`first`: each one of a series comes by itself."""
        found: list[OwnChange | OwnGone] = []
        odd = 0
        for item in items:
            there = text(item.get("id"))
            if there and item.get("type") == "seriesMaster" and "@removed" not in item:
                self._series.pop(there, None)
                if _is_whole(item):
                    self._series[there] = item
        for item in items:
            there = text(item.get("id"))
            if not there:
                odd += 1
                continue
            if "@removed" in item:
                if _mark(there) in self._there and not first:
                    self._begin_anew()
                found.append(OwnGone(there))
                continue
            some = [item]
            if item.get("type") == "seriesMaster":
                if _mark(there) in self._there and not first:
                    self._begin_anew()
                self._there.add(_mark(there))
                try:
                    some = [] if first else await self._each_of(there)
                except (Answered, ScopeMissing, TooLong, Unreadable):
                    some, odd = [], odd + 1
            elif series := text(item.get("seriesMasterId")):
                self._there.add(_mark(series))
            for one in some:
                try:
                    found.append(await self._entry(one))
                except (
                    Unreadable,
                    AttributeError,
                    KeyError,
                    TypeError,
                    ValueError,
                    OverflowError,
                ):
                    odd += 1
        if odd:
            logger.warning("own: %d appointments that cannot be read were left out", odd)
        return found

    async def _each_of(self, series: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        url = f"{_event(series)}/instances"
        params: dict[str, str] | None = {
            "startDateTime": iso(self.window.since),
            "endDateTime": iso(self.window.until),
            **_SELECT,
        }
        for _ in range(_MOST_PAGES):
            try:
                page = await self.graph.page(url, _KEEP, params, size=PAGE_SIZE, prefer=(_IN_UTC,))
            except NotThere:
                return found
            found += page.items
            if page.link is None:
                return found
            url, params = page.link, None
        raise Unreadable

    async def _entry(self, item: dict[str, Any]) -> OwnChange | OwnGone:
        there = text(item.get("id"))
        if not there:
            raise ValueError("no id")
        try:
            series = text(item.get("seriesMasterId"))
            if not _is_whole(item) and series and "start" in item and "end" in item:
                item = {**await self._of_series(series), **item}
            if not _is_whole(item):
                item = {**item, **await self.graph.one(_event(there), _KEEP, _SELECT, _IN_UTC)}
        except NotThere:
            return OwnGone(there)
        all_day = item.get("isAllDay") is True
        if all_day:
            starts, ends = days(
                _day(item["start"], item.get("originalStartTimeZone")),
                _day(item["end"], item.get("originalEndTimeZone")),
            )
        else:
            starts, ends = _in_utc(item["start"]), _in_utc(item["end"])
        location = item.get("location")
        organizer = participant(item.get("organizer"), "with")
        people = participants(item.get("attendees"), "with")
        if organizer is not None and organizer.mail not in {who.mail for who in people}:
            people.insert(0, organizer)
        return OwnChange(
            there=there,
            kind="appointment",
            title=text(item.get("subject")),
            starts_at=starts,
            ends_at=ends,
            all_day=all_day,
            place=text(location.get("displayName")) or None if isinstance(location, dict) else None,
            url=web(item.get("webLink")),
            cancelled=item.get("isCancelled") is True,
            people=people,
        )

    async def _of_series(self, series: str) -> dict[str, Any]:
        if series not in self._series:
            whole = await self.graph.one(_event(series), _KEEP, _SELECT, _IN_UTC)
            self._series[series] = whole
        return self._series[series]


def _event(there: str) -> str:
    return f"{GRAPH}/me/events/{quote(there, safe='')}"


def _is_whole(item: dict[str, Any]) -> bool:
    return all(name in item for name in ("subject", "start", "end", "isAllDay", "isCancelled"))


def _mark(there: str) -> str:
    """Of a series, short: they are kept with the token."""
    return hashlib.blake2s(there.encode("utf-8", "replace"), digest_size=6).hexdigest()


def _is_utc(said: Mapping[str, Any]) -> bool:
    return text(said.get("timeZone") or "UTC").lower() in _UTC


def _in_utc(said: Mapping[str, Any]) -> dt.datetime:
    if not _is_utc(said):
        # Hours off would be worse than not there.
        raise ValueError("not in the zone that was asked for")
    return moment(said["dateTime"])


def _day(said: Mapping[str, Any], zone: Any) -> dt.date:
    """The day that begins then: the date itself, or, if the midnight of another zone is
    said in UTC, the date there."""
    midnight = moment(said["dateTime"])
    if not _is_utc(said) or midnight.time() == dt.time():
        return midnight.date()
    zone = text(zone)
    if zone in _BEYOND:
        return (midnight + dt.timedelta(hours=_BEYOND[zone])).date()
    try:
        return midnight.astimezone(ZoneInfo(zone)).date()
    except (KeyError, OSError, ValueError):
        # None by that name here. Windows has names of its own.
        return (midnight + dt.timedelta(hours=12)).date()
