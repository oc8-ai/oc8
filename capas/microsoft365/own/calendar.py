"""The appointments of a member's own calendar.

Graph sends each one of a series, but may say of it only when it is; the rest is in the
series itself. That a series was renamed may be said of the series alone."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import AsyncIterator
from typing import Any, Final
from urllib.parse import quote

from oc8.oauth.http import get_client
from oc8.world.own.contract import (
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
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
_PREFER: Final = 'outlook.timezone="UTC", odata.maxpagesize=50'
_HALF_A_DAY: Final = dt.timedelta(hours=12)


class Calendar:
    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        async with get_client() as client:
            reading = _Reading(Graph(client, login.fields.get("access_token", "")), window)
            link = token["link"] if token else f"{GRAPH}/me/calendarView/delta"
            between = {"startDateTime": iso(window.since), "endDateTime": iso(window.until)}
            params = None if token else between
            first = token is None or token.get("first") is True
            while True:
                page = await reading.graph.page(link, _KEEP, params, _PREFER)
                for entry in await reading.entries(page.items, first=first):
                    yield entry
                if page.link is None:
                    raise GraphFailed("no link to go on from")
                link, params = page.link, None
                yield OwnToken({"link": link, "first": first and not page.up_to_date})
                if page.up_to_date:
                    return


class _Reading:
    def __init__(self, graph: Graph, window: Window) -> None:
        self.graph, self.window = graph, window
        self._series: dict[str, dict[str, Any]] = {}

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
                found.append(OwnGone(there))
                continue
            some = [item]
            if item.get("type") == "seriesMaster":
                try:
                    some = [] if first else await self._each_of(there)
                except (Answered, ScopeMissing):
                    some, odd = [], odd + 1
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
        url: str | None = f"{_event(series)}/instances"
        params: dict[str, str] | None = {
            "startDateTime": iso(self.window.since),
            "endDateTime": iso(self.window.until),
            **_SELECT,
        }
        while url is not None:
            try:
                page = await self.graph.page(url, _KEEP, params, _PREFER)
            except NotThere:
                break
            found += page.items
            url, params = page.link, None
        return found

    async def _entry(self, item: dict[str, Any]) -> OwnChange | OwnGone:
        there = text(item.get("id"))
        if not there:
            raise ValueError("no id")
        try:
            series = text(item.get("seriesMasterId"))
            if not _is_whole(item) and series and "start" in item and "end" in item:
                item = {**await self._of_series(series), **item}
            if not _is_whole(item):
                item = {**item, **await self.graph.one(_event(there), _KEEP, _SELECT, _PREFER)}
        except NotThere:
            return OwnGone(there)
        all_day = item.get("isAllDay") is True
        starts, ends = moment(item["start"]["dateTime"]), moment(item["end"]["dateTime"])
        if all_day:
            starts, ends = days(_day(starts), _day(ends))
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
            whole = await self.graph.one(_event(series), _KEEP, _SELECT, _PREFER)
            self._series[series] = whole
        return self._series[series]


def _event(there: str) -> str:
    return f"{GRAPH}/me/events/{quote(there, safe='')}"


def _is_whole(item: dict[str, Any]) -> bool:
    return all(name in item for name in ("subject", "start", "end", "isAllDay", "isCancelled"))


def _day(midnight: dt.datetime) -> dt.date:
    """The day that begins then. If it was the midnight of another zone, it is some hours
    off in UTC, before or after."""
    return (midnight + _HALF_A_DAY).date()
