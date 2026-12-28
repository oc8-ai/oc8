"""The feeds of a member's own calendar and mails (own/) against a Microsoft Graph that is
not there, behind core's transport seam (`oc8.oauth.http`)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import sys
import time
import tracemalloc
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
import pytest

from oc8.capas.contributions import PluginContributions
from oc8.capas.loader import import_entry_point
from oc8.oauth import http as oauth_http
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoMailbox,
    NoSuchService,
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    Participant,
    ResyncRequired,
    ScopeMissing,
    Window,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    for stale in [n for n in sys.modules if n == "own" or n.startswith("own.")]:
        del sys.modules[stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import own.answer as answer  # noqa: E402
import own.calendar as calendar  # noqa: E402
import own.chats as chats  # noqa: E402
import own.graph as client  # noqa: E402
import own.mail as mail  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio

NOW = dt.datetime(2027, 1, 11, 9, tzinfo=dt.UTC)
WINDOW = Window.at(NOW)
SINCE = "2026-10-13T09:00:00Z"
TOKEN = "eyJ-graph-access-token-XYZ"
LOGIN = OwnLogin("ada@acme.example", provider="microsoft", fields={"access_token": TOKEN})
#: Stands in the text of every mail and appointment.
SECRET = "GEHEIM-4711"
MAX = {"emailAddress": {"name": "Max", "address": "max@kunde.example"}}
ADA = {"emailAddress": {"name": "Ada", "address": "ada@acme.example"}}
GRAPH = "https://graph.microsoft.com/v1.0"
DELTA = {
    "calendar": "/v1.0/me/calendarView/delta",
    "inbox": "/v1.0/me/mailFolders/inbox/messages/delta",
    "sentitems": "/v1.0/me/mailFolders/sentitems/messages/delta",
}


def at(day: int, hour: int = 9, minute: int = 0) -> str:
    return f"2027-01-{day:02}T{hour:02}:{minute:02}:00Z"


def graph_time(text: str) -> dict[str, str]:
    return {"dateTime": text.replace("Z", ".0000000"), "timeZone": "UTC"}


def appointment(there: str, day: int = 12, **fields: Any) -> dict[str, Any]:
    return {
        "id": there,
        "type": "singleInstance",
        "seriesMasterId": None,
        "subject": f"About {there}",
        "start": graph_time(at(day, 9)),
        "end": graph_time(at(day, 10)),
        "isAllDay": False,
        "isCancelled": False,
        "location": {"displayName": "Room 1"},
        "organizer": MAX,
        "attendees": [{"type": "required", **ADA}],
        "webLink": f"https://outlook.office365.com/{there}",
        "body": {"contentType": "html", "content": SECRET},
        "bodyPreview": SECRET,
        **fields,
    }


def message(there: str, received: str = at(10), **fields: Any) -> dict[str, Any]:
    return {
        "id": there,
        "subject": f"About {there}",
        "from": MAX,
        "toRecipients": [ADA],
        "ccRecipients": [],
        "receivedDateTime": received,
        "sentDateTime": received,
        "conversationId": "thread-1",
        "webLink": f"https://outlook.office365.com/{there}",
        "isDraft": False,
        "body": {"contentType": "html", "content": SECRET},
        "bodyPreview": SECRET,
        **fields,
    }


def gone(there: str) -> dict[str, Any]:
    return {"id": there, "@removed": {"reason": "deleted"}}


class FakeGraph:
    """Collections with a log of what is said to have changed in them."""

    def __init__(self) -> None:
        self.there: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in DELTA}
        self.log: dict[str, list[dict[str, Any]]] = {name: [] for name in DELTA}
        self.instances: dict[str, list[dict[str, Any]]] = {}
        self.size = 100
        self.host = "https://graph.microsoft.com"
        self.requests: list[httpx.Request] = []
        #: The most mails of a first round, as Graph says nothing of the others.
        self.most = 100
        self.rounds: list[list[dict[str, Any]]] = []
        self.began: list[int] = []
        #: When a mail really came: Graph says it to the second, and compares it exactly.
        self.exactly: dict[str, str] = {}
        #: Answers a request in place of the mailbox, if it wants to.
        #: The chats of the member, whose own id this is.
        self.chats: list[dict[str, Any]] = []
        self.me = "ME-1"
        self.instead: Callable[[httpx.Request], httpx.Response | None] = lambda _: None

    def put(self, where: str, *items: dict[str, Any], said: bool = True) -> None:
        for item in items:
            self.there[where][item["id"]] = item
            if said:
                self.log[where].append(item)

    def drop(self, where: str, *there: str) -> None:
        for one in there:
            del self.there[where][one]
            self.log[where].append(gone(one))

    def paths(self) -> list[str]:
        return [unquote(request.url.path) for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        url = urlsplit(str(request.url))
        assert url.netloc == "graph.microsoft.com"
        if (answer := self.instead(request)) is not None:
            return answer
        path = unquote(url.path)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        for name, delta in DELTA.items():
            if path == delta:
                return self._delta(name, query)
            if path == delta.removesuffix("/delta"):
                return self._listed(name, query)
        if path == "/v1.0/me":
            return httpx.Response(200, json=self._selected({"id": self.me, "mail": SECRET}, query))
        if path == "/v1.0/me/chats":
            return self._chats(query)
        if path.startswith("/v1.0/chats/") and path.endswith("/members"):
            # It takes no parameters.
            assert not query.keys() - {"$skip"}
            found = [one for one in self.chats if one["id"] == path.split("/")[3]]
            if not found:
                return httpx.Response(404, json={"error": {"code": "NotFound"}})
            return self._part(found[0]["members"], query, f"{self.host}{quote(path)}")
        there = path.split("/")[4]
        if path.endswith("/instances"):
            assert query["startDateTime"] < query["endDateTime"]
            if there not in self.instances:
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            return self._answer(self.instances[there], query, f"{self.host}{path}")
        for items in self.there.values():
            if there in items:
                return httpx.Response(200, json=self._selected(items[there], query))
        return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})

    def _delta(self, name: str, query: dict[str, str]) -> httpx.Response:
        if "$deltatoken" in query:
            start = int(query["$deltatoken"])
            items = self.log[name][start:]
        elif "$skiptoken" in query:
            which, offset = query["$skiptoken"].split("-")
            return self._round(name, int(which), int(offset))
        elif name == "calendar":
            # It takes no `$select`: the texts come along.
            assert "$select" not in query
            assert query["startDateTime"] == "2026-10-13T09:00:00Z"
            assert query["endDateTime"] == "2027-07-10T09:00:00Z"
            self.rounds.append(list(self.there[name].values()))
            self.began.append(len(self.log[name]))
            return self._round(name, len(self.rounds) - 1, 0)
        else:
            assert query["$filter"] == "receivedDateTime ge 2026-10-13T09:00:00Z"
            assert query["$orderby"] == "receivedDateTime desc"
            self.rounds.append(
                [self._selected(one, query) for one in self._newest(name)][: self.most]
            )
            self.began.append(len(self.log[name]))
            return self._round(name, len(self.rounds) - 1, 0)
        link = f"{self.host}{DELTA[name]}?$deltatoken={len(self.log[name])}"
        said = {"value": items, "@odata.deltaLink": link}
        return httpx.Response(200, json=said)

    def _newest(self, name: str) -> list[dict[str, Any]]:
        since = [one for one in self.there[name].values() if one["receivedDateTime"] >= SINCE]
        return sorted(since, key=lambda one: one["receivedDateTime"], reverse=True)

    def _round(self, name: str, which: int, offset: int) -> httpx.Response:
        items = self.rounds[which]
        said: dict[str, Any] = {"value": items[offset : offset + self.size]}
        base = f"{self.host}{DELTA[name]}"
        if offset + self.size < len(items):
            said["@odata.nextLink"] = f"{base}?$skiptoken={which}-{offset + self.size}"
        else:
            said["@odata.deltaLink"] = f"{base}?$deltatoken={self.began[which]}"
        return httpx.Response(200, json=said)

    def _listed(self, name: str, query: dict[str, str]) -> httpx.Response:
        items = self._newest(name)
        for part in query["$filter"].split(" and "):
            _, how, when = part.split(" ")
            items = [
                one
                for one in items
                if (
                    self._came(one) >= when.rstrip("Z")
                    if how == "ge"
                    else self._came(one) <= when.rstrip("Z")
                )
            ]
        assert query["$orderby"] == "receivedDateTime desc"
        return self._answer(items, query, f"{self.host}{DELTA[name].removesuffix('/delta')}")

    def _answer(
        self, items: list[dict[str, Any]], query: dict[str, str], base: str = ""
    ) -> httpx.Response:
        skip = int(query.pop("$skip", 0))
        said: dict[str, Any] = {
            "value": [self._selected(one, query) for one in items[skip : skip + self.size]]
        }
        if base and skip + self.size < len(items):
            on = httpx.QueryParams({**query, "$skip": str(skip + self.size)})
            said["@odata.nextLink"] = f"{base}?{on}"
        return httpx.Response(200, json=said)

    def _chats(self, query: dict[str, str]) -> httpx.Response:
        assert query["$expand"] == "members,lastMessagePreview"
        assert query["$orderby"] == "lastMessagePreview/createdDateTime desc"
        size = int(query["$top"])
        assert size <= 50 and "$select" not in query

        def last(one: dict[str, Any]) -> str:
            return ((one.get("lastMessagePreview") or {}).get("createdDateTime")) or ""

        newest = sorted(self.chats, key=last, reverse=True)
        skip = int(query.pop("$skip", 0))
        left, page = 25, []
        for one in newest[skip : skip + size]:
            # As documented: so many members in one answer, whatever chats they are of.
            page.append({**one, "members": one["members"][:left]})
            left -= len(page[-1]["members"])
        said: dict[str, Any] = {"value": page}
        if skip + size < len(newest):
            on = httpx.QueryParams({**query, "$skip": str(skip + size)})
            said["@odata.nextLink"] = f"{self.host}/v1.0/me/chats?{on}"
        return httpx.Response(200, json=said)

    def _part(self, items: list[Any], query: dict[str, str], base: str) -> httpx.Response:
        skip = int(query.get("$skip", 0))
        said: dict[str, Any] = {"value": items[skip : skip + self.size]}
        if skip + self.size < len(items):
            said["@odata.nextLink"] = f"{base}?$skip={skip + self.size}"
        return httpx.Response(200, json=said)

    def _came(self, item: dict[str, Any]) -> str:
        """Without its zone, so that it compares as the time does."""
        return self.exactly.get(item["id"], str(item["receivedDateTime"])).rstrip("Z")

    def _selected(self, item: dict[str, Any], query: dict[str, str]) -> dict[str, Any]:
        return {name: item[name] for name in query["$select"].split(",") if name in item}


@pytest.fixture
def graph() -> Iterator[FakeGraph]:
    fake = FakeGraph()
    oauth_http.set_transport_override(httpx.MockTransport(fake))
    yield fake
    oauth_http.set_transport_override(None)


class Reader:
    """Core, as far as a feed knows it."""

    def __init__(self, feed: Any) -> None:
        self.feed = feed
        self.login = LOGIN
        self.window = WINDOW
        self.token: dict[str, Any] | None = None
        self.entries: dict[str, OwnChange] = {}
        self.said: list[Any] = []

    async def read(self, pages: int | None = None) -> None:
        """Up to date, or until so many tokens came."""
        stream = self.feed.changes(self.login, self.token, self.window)
        try:
            async for item in stream:
                self.said.append(item)
                if isinstance(item, OwnToken):
                    # As the database keeps it.
                    self.token = json.loads(json.dumps(item.value))
                    pages = pages - 1 if pages is not None else None
                    if pages == 0:
                        return
                elif isinstance(item, OwnGone):
                    self.entries.pop(item.there, None)
                else:
                    self.entries[item.there] = item
        finally:
            await stream.aclose()


@pytest.fixture
def appointments() -> Reader:
    return Reader(calendar.Calendar())


@pytest.fixture
def mails() -> Reader:
    return Reader(mail.Mail())


# ----------------------------------------------------------------------- the calendar


async def test_an_appointment(graph: FakeGraph, appointments: Reader) -> None:
    graph.put("calendar", appointment("a"))
    await appointments.read()
    assert appointments.entries == {
        "a": OwnChange(
            there="a",
            kind="appointment",
            title="About a",
            starts_at=dt.datetime(2027, 1, 12, 9, tzinfo=dt.UTC),
            ends_at=dt.datetime(2027, 1, 12, 10, tzinfo=dt.UTC),
            place="Room 1",
            url="https://outlook.office365.com/a",
            people=[
                Participant("max@kunde.example", "Max", "with"),
                Participant("ada@acme.example", "Ada", "with"),
            ],
        )
    }
    assert all('outlook.timezone="UTC"' in one.headers["Prefer"] for one in graph.requests)


async def test_the_calendar_goes_on_where_it_was(graph: FakeGraph, appointments: Reader) -> None:
    graph.size = 2
    graph.put("calendar", *(appointment(str(n)) for n in range(5)))
    await appointments.read(pages=1)
    assert len(appointments.entries) == 2
    await appointments.read()
    assert len(appointments.entries) == 5
    graph.put("calendar", appointment("1", subject="Later", start=graph_time(at(13, 9))))
    graph.put("calendar", appointment("2", isCancelled=True))
    graph.drop("calendar", "3")
    before = len(graph.requests)
    await appointments.read()
    assert len(graph.requests) == before + 1
    assert sorted(appointments.entries) == ["0", "1", "2", "4"]
    assert appointments.entries["1"].title == "Later"
    assert appointments.entries["1"].starts_at == dt.datetime(2027, 1, 13, 9, tzinfo=dt.UTC)
    assert appointments.entries["2"].cancelled


@pytest.mark.parametrize(
    ("begins", "ends"),
    [
        (at(12, 0), at(14, 0)),
        # The midnights of Berlin and of New York.
        (at(11, 23), at(13, 23)),
        (at(12, 5), at(14, 5)),
    ],
)
async def test_an_all_day_appointment_has_its_days(
    graph: FakeGraph, appointments: Reader, begins: str, ends: str
) -> None:
    fields = {"isAllDay": True, "start": graph_time(begins), "end": graph_time(ends)}
    graph.put("calendar", appointment("a", **fields))
    await appointments.read()
    found = appointments.entries["a"]
    assert found.all_day
    assert found.starts_at == dt.datetime(2027, 1, 12, tzinfo=dt.UTC)
    assert found.ends_at == dt.datetime(2027, 1, 14, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("zone", "off"),
    [
        ("New Zealand Standard Time", 13),
        ("New Zealand Standard Time", 12),
        ("Tonga Standard Time", 13),
        ("Line Islands Standard Time", 14),
        ("Chatham Islands Standard Time", 13.75),
        ("Pacific/Kiritimati", 14),
        ("Hawaiian Standard Time", -10),
        ("UTC-11", -11),
        ("Dateline Standard Time", -12),
        ("Pacific/Honolulu", -10),
        ("tzone://Microsoft/Custom", 5.5),
        ("../../etc/passwd", 2),
        ("x" * 5000, -3),
        (None, 12),
        (7, -5),
    ],
)
@pytest.mark.parametrize("named", ["in UTC", "as the day"])
async def test_a_day_is_that_of_its_own_zone(
    graph: FakeGraph, appointments: Reader, zone: Any, off: float, named: str
) -> None:
    def said(day: int) -> dict[str, Any]:
        midnight = dt.datetime(2027, 1, day)
        if named == "in UTC":
            midnight -= dt.timedelta(hours=off)
        return {"dateTime": midnight.isoformat() + ".0000000", "timeZone": "UTC"}

    fields = {"isAllDay": True, "start": said(12), "end": said(13)}
    zones = {"originalStartTimeZone": zone, "originalEndTimeZone": zone}
    graph.put("calendar", appointment("a", **fields, **(zones if zone is not None else {})))
    await appointments.read()
    found = appointments.entries["a"]
    assert found.starts_at == dt.datetime(2027, 1, 12, tzinfo=dt.UTC)
    assert found.ends_at == dt.datetime(2027, 1, 13, tzinfo=dt.UTC)


async def test_an_answer_in_another_zone_than_was_asked_for(
    graph: FakeGraph, appointments: Reader, caplog: pytest.LogCaptureFixture
) -> None:
    def said(day: int, hour: int, zone: str) -> dict[str, str]:
        return {"dateTime": f"2027-01-{day}T{hour:02}:00:00", "timeZone": zone}

    west = "W. Europe Standard Time"
    graph.put(
        "calendar",
        appointment("timed", start=said(12, 9, west), end=said(12, 10, west)),
        appointment("day", isAllDay=True, start=said(12, 0, west), end=said(13, 0, west)),
        appointment("utc", start=said(12, 9, "tzone://Microsoft/Utc"), end=said(12, 10, "utc")),
    )
    await appointments.read()
    # An hour off would be worse than not there.
    assert sorted(appointments.entries) == ["day", "utc"] and "1 appointments" in caplog.text
    assert appointments.entries["day"].starts_at == dt.datetime(2027, 1, 12, tzinfo=dt.UTC)


def _occurrence(there: str, day: int) -> dict[str, Any]:
    """As little as Graph may say of one of a series."""
    return {
        "id": there,
        "type": "occurrence",
        "seriesMasterId": "series",
        "start": graph_time(at(day, 9)),
        "end": graph_time(at(day, 10)),
    }


@pytest.mark.parametrize("comes", ["before", "after", "not at all"])
async def test_a_series_is_each_of_its_appointments(
    graph: FakeGraph, appointments: Reader, comes: str
) -> None:
    series = appointment("series", 5, type="seriesMaster", subject="Weekly")
    each = [_occurrence("s1", 12), _occurrence("s2", 19)]
    moved = appointment("s3", 27, type="exception", seriesMasterId="series", subject="Moved")
    order = {"before": [series, *each], "after": [*each, series], "not at all": each}[comes]
    graph.put("calendar", *order, moved)
    if comes == "not at all":
        elsewhere = graph.there["inbox"]
        elsewhere["series"] = series
    await appointments.read()
    assert {one.there: (one.title, one.starts_at.day) for one in appointments.entries.values()} == {
        "s1": ("Weekly", 12),
        "s2": ("Weekly", 19),
        "s3": ("Moved", 27),
    }
    assert appointments.entries["s1"].people
    # The series is asked for once at most.
    asked = [path for path in graph.paths() if "/me/events/" in path]
    assert asked == (["/v1.0/me/events/series"] if comes == "not at all" else [])


async def test_a_series_that_cannot_be_read_does_not_stop_the_others(
    graph: FakeGraph, appointments: Reader
) -> None:
    await appointments.read()
    graph.put("calendar", appointment("series", type="seriesMaster"), appointment("a"))
    graph.instead = lambda request: (
        httpx.Response(500) if request.url.path.endswith("/instances") else None
    )
    await appointments.read()
    assert list(appointments.entries) == ["a"]


async def test_a_series_that_is_renamed_renames_each(
    graph: FakeGraph, appointments: Reader
) -> None:
    series = appointment("series", 5, type="seriesMaster", subject="Weekly")
    graph.put("calendar", series, _occurrence("s1", 12), _occurrence("s2", 19))
    await appointments.read()
    graph.put("calendar", {**series, "subject": "Monthly"})
    graph.instances["series"] = [
        appointment(one, day, type="occurrence", seriesMasterId="series", subject="Monthly")
        for one, day in (("s1", 12), ("s2", 19))
    ]
    await appointments.read()
    assert {one.title for one in appointments.entries.values()} == {"Monthly"}
    assert sorted(appointments.entries) == ["s1", "s2"]


async def test_a_series_of_several_pages(graph: FakeGraph, appointments: Reader) -> None:
    await appointments.read()
    graph.size = 2
    graph.put("calendar", appointment("series", type="seriesMaster"))
    graph.instances["series"] = [
        appointment(f"s{n}", 12 + n, type="occurrence", seriesMasterId="series") for n in range(5)
    ]
    await appointments.read()
    assert len(appointments.entries) == 5


async def test_a_series_without_an_end_stops_no_other(
    graph: FakeGraph, appointments: Reader
) -> None:
    await appointments.read()
    graph.put("calendar", appointment("series", type="seriesMaster"), appointment("a"))
    more = {"value": [], "@odata.nextLink": f"{GRAPH}/me/events/series/instances?$skip=1"}
    graph.instead = lambda request: (
        httpx.Response(200, json=more) if request.url.path.endswith("/instances") else None
    )
    async with asyncio.timeout(5):
        await appointments.read()
    assert list(appointments.entries) == ["a"] and len(graph.requests) < 30


async def test_a_series_that_is_gone_while_it_is_listed(
    graph: FakeGraph, appointments: Reader
) -> None:
    await appointments.read()
    graph.put("calendar", appointment("series", type="seriesMaster"), appointment("a"))
    await appointments.read()
    assert list(appointments.entries) == ["a"]


@pytest.mark.parametrize("how", ["moved", "removed"])
async def test_a_changed_series_is_read_anew_with_the_calendar(
    graph: FakeGraph, appointments: Reader, how: str
) -> None:
    """Which of its appointments are no more, Graph does not say. Once an hour is enough."""
    series = appointment("series", 5, type="seriesMaster", subject="Weekly")
    graph.put("calendar", series, _occurrence("s1", 12), appointment("a"))
    await appointments.read()

    async def change(day: int, minutes: int) -> None:
        for old in [one for one in graph.there["calendar"] if one not in ("a", "series")]:
            del graph.there["calendar"][old]
        if how == "removed" and day == 14:
            graph.drop("calendar", "series")
        else:
            graph.put("calendar", series)
            graph.put("calendar", _occurrence(f"s{day}", day), said=False)
        graph.instances["series"] = [
            appointment(f"s{day}", day, type="occurrence", seriesMasterId="series")
        ]
        now = NOW + dt.timedelta(minutes=minutes)
        appointments.window = Window(WINDOW.since + (now - NOW), WINDOW.until + (now - NOW))

    await change(13, 30)
    await appointments.read()
    # What is new is there at once.
    assert "s13" in appointments.entries
    await change(14, 50)
    await appointments.read()
    later = dt.timedelta(minutes=61)
    appointments.window = Window(WINDOW.since + later, WINDOW.until + later)
    with pytest.raises(ResyncRequired):
        await appointments.read()
    # As core does.
    appointments.token, appointments.window = None, WINDOW
    appointments.entries.clear()
    await appointments.read()
    assert set(appointments.entries) == ({"a"} if how == "removed" else {"a", "s14"})
    before = len(graph.requests)
    await appointments.read()
    assert len(graph.requests) == before + 1


async def test_a_new_series_or_one_of_an_old_one_needs_no_new_reading(
    graph: FakeGraph, appointments: Reader
) -> None:
    graph.put("calendar", appointment("series", 5, type="seriesMaster"), _occurrence("s1", 12))
    graph.put("calendar", _occurrence("s2", 19))
    await appointments.read()
    later = dt.timedelta(hours=2)
    appointments.window = Window(WINDOW.since + later, WINDOW.until + later)
    graph.drop("calendar", "s1")
    graph.put("calendar", appointment("s2", 20, type="exception", seriesMasterId="series"))
    graph.put("calendar", appointment("new", type="seriesMaster"))
    graph.instances["new"] = [appointment("n1", type="occurrence", seriesMasterId="new")]
    await appointments.read()
    assert sorted(appointments.entries) == ["n1", "s2"]


@pytest.mark.parametrize("found", [True, False])
async def test_an_appointment_that_is_gone_while_it_is_fetched(
    graph: FakeGraph, appointments: Reader, found: bool
) -> None:
    await appointments.read()
    appointments.entries["x"] = OwnChange("x", "appointment", "Old", NOW)
    if found:
        graph.there["calendar"]["x"] = appointment("x")
    graph.log["calendar"].append({"id": "x", "subject": "New"})
    await appointments.read()
    assert ("x" in appointments.entries) == found


# --------------------------------------------------------------------------- the mails


async def test_a_mail_received_and_one_sent(graph: FakeGraph, mails: Reader) -> None:
    graph.put("inbox", message("in", at(10), ccRecipients=[MAX]))
    sent = message("out", at(9, 8), sentDateTime=at(9, 7), toRecipients=[MAX])
    graph.put("sentitems", {**sent, "from": ADA})
    await mails.read()
    received, sent_one = mails.entries["in"], mails.entries["out"]
    assert received == OwnChange(
        there="in",
        kind="mail",
        title="About in",
        starts_at=dt.datetime(2027, 1, 10, 9, tzinfo=dt.UTC),
        thread="thread-1",
        url="https://outlook.office365.com/in",
        people=(
            Participant("max@kunde.example", "Max", "from"),
            Participant("ada@acme.example", "Ada", "to"),
            Participant("max@kunde.example", "Max", "to"),
        ),
    )
    assert sent_one.outgoing
    assert sent_one.starts_at.hour == 7


@pytest.mark.parametrize("most", [100, 9])
@pytest.mark.parametrize("when", range(1, 7))
async def test_a_full_mailbox_is_read_in_parts_and_nothing_is_left_out(
    graph: FakeGraph, mails: Reader, most: int, when: int
) -> None:
    """Meanwhile some are deleted, and one comes."""
    graph.size, graph.most = 3, most
    graph.put("inbox", *(message(f"m{n:02}", at(1 + n // 2, n % 2)) for n in range(20)))
    graph.put("inbox", message("old", "2026-10-13T08:59:59Z"))
    asked = 0
    while len([one for one in mails.said if isinstance(one, OwnToken)]) < 8:
        await mails.read(pages=1)
        asked += 1
        if asked == when:
            dropped = sorted(mails.entries)[:3]
            graph.drop("inbox", *dropped)
            graph.put("inbox", message("new", at(11)))
    await mails.read()
    assert sorted(mails.entries) == sorted(graph.there["inbox"].keys() - {"old"})


async def test_more_mails_in_one_second_than_fit_on_a_page(graph: FakeGraph, mails: Reader) -> None:
    graph.size, graph.most = 2, 1
    graph.put("inbox", *(message(f"m{n}", at(5)) for n in range(7)), message("x", at(4)))
    await mails.read()
    assert len(mails.entries) == 8


async def test_mails_within_the_last_second_of_a_page_are_not_passed_over(
    graph: FakeGraph, mails: Reader
) -> None:
    graph.size, graph.most = 2, 1
    graph.put("inbox", *(message(f"m{n}", at(5)) for n in range(5)))
    graph.exactly = {f"m{n}": f"2027-01-05T09:00:00.{n + 1}Z" for n in range(5)}
    await mails.read()
    assert len(mails.entries) == 5


async def test_a_mail_from_the_end_of_all_times_stops_no_other(
    graph: FakeGraph, mails: Reader
) -> None:
    graph.size, graph.most = 2, 1
    graph.put("inbox", message("far", "9999-12-31T23:59:59Z"), message("a"), message("b"))
    await mails.read()
    assert {"a", "b"} <= set(mails.entries)


async def test_a_mail_that_is_moved_changed_or_deleted(graph: FakeGraph, mails: Reader) -> None:
    graph.put("inbox", *(message(one) for one in ("moved", "deleted", "changed", "read")))
    await mails.read()
    graph.drop("inbox", "moved", "deleted")
    graph.put("inbox", {**message("changed"), "subject": "Other"}, said=False)
    # Only what changed is said, and of one that was read nothing that is kept.
    graph.log["inbox"] += [{"id": "changed", "subject": "Other"}, {"id": "read", "isRead": True}]
    before = len(graph.requests)
    await mails.read()
    assert sorted(mails.entries) == ["changed", "read"]
    assert mails.entries["changed"].title == "Other"
    assert mails.entries["changed"].people
    assert "/v1.0/me/messages/read" not in graph.paths()[before:]


async def test_a_mail_that_is_gone_while_it_is_fetched(graph: FakeGraph, mails: Reader) -> None:
    graph.put("inbox", message("a"), message("b"))
    await mails.read()
    del graph.there["inbox"]["a"]
    graph.log["inbox"].append({"id": "a", "subject": "New"})
    await mails.read()
    assert list(mails.entries) == ["b"]


async def test_no_more_people_than_core_keeps(graph: FakeGraph, mails: Reader) -> None:
    graph.put("inbox", message("a", toRecipients=[ADA] * 100_000), message("b"))
    began = time.monotonic()
    await mails.read()
    assert time.monotonic() - began < 6
    assert len(mails.entries["a"].people) <= 401 and "b" in mails.entries


async def test_a_draft_is_left_out(graph: FakeGraph, mails: Reader) -> None:
    graph.put("inbox", message("a"), message("draft", isDraft=True))
    await mails.read()
    assert list(mails.entries) == ["a"]


# ------------------------------------------------------------------------------- both


@pytest.fixture(params=["calendar", "inbox"])
def either(request: pytest.FixtureRequest, appointments: Reader, mails: Reader) -> Any:
    calendars = request.param == "calendar"
    return (
        request.param,
        appointments if calendars else mails,
        (appointment if calendars else message),
    )


async def test_no_text_of_any_gets_out(
    graph: FakeGraph,
    either: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    where, reader, one = either
    # Not even as far as what reads the entries.
    page, seen = client.Graph.page, []

    async def spied(*args: Any, **kwargs: Any) -> Any:
        found = await page(*args, **kwargs)
        seen.extend(found.items)
        return found

    monkeypatch.setattr(client.Graph, "page", spied)
    caplog.set_level(logging.DEBUG)
    odd = {**one("odd"), "start": SECRET, "receivedDateTime": SECRET, "subject": SECRET}
    graph.put(where, one("a"), odd)
    await reader.read()
    graph.put(where, one("b"), {**odd, "id": "odder"})
    await reader.read()
    assert {"a", "b"} <= set(reader.entries)
    assert seen and not any({"body", "bodyPreview"} & set(item) for item in seen)
    assert SECRET not in repr([vars(item) for item in reader.said])
    assert SECRET not in caplog.text
    assert "About" not in caplog.text and "kunde.example" not in caplog.text
    assert "left out" in caplog.text


async def test_one_odd_entry_does_not_stop_the_others(graph: FakeGraph, either: Any) -> None:
    where, reader, one = either
    people = {"attendees": [None, 7, {"emailAddress": None}], "toRecipients": "x", "from": 3}
    graph.put(where, one("a", **people, organizer=[], location=5, webLink="javascript:x"))
    graph.put(where, one("b", start={"dateTime": 5}, receivedDateTime="soon"))
    graph.put(where, one("c", subject=None))
    graph.log[where] = []
    graph.instead = lambda request: (
        # One that cannot be fetched either.
        httpx.Response(500, json={"error": {"code": "ErrorInternalServerError"}})
        if request.url.path.endswith("/b")
        else None
    )
    await reader.read()
    assert sorted(reader.entries) == ["a", "c"]
    assert (reader.entries["a"].people, reader.entries["a"].url) in [([], None), ((), None)]
    assert reader.entries["c"].title == ""


@pytest.mark.parametrize(
    ("status", "code"), [(410, "Gone"), (410, "syncStateNotFound"), (400, "SyncStateNotFound")]
)
async def test_a_link_that_ran_out(graph: FakeGraph, either: Any, status: int, code: str) -> None:
    where, reader, one = either
    graph.put(where, one("a"))
    await reader.read()
    graph.instead = lambda _: httpx.Response(status, json={"error": {"code": code}})
    with pytest.raises(ResyncRequired):
        await reader.read()


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "BadRequest"), (404, "ErrorItemNotFound"), (404, ""), (400, "ErrorInvalidUrlQuery")],
)
@pytest.mark.parametrize("pages", [1, None])
async def test_a_link_that_is_refused_in_any_way_is_not_tried_for_ever(
    graph: FakeGraph, either: Any, status: int, code: str, pages: int | None
) -> None:
    where, reader, one = either
    graph.size, graph.most = 2, 3
    graph.put(where, *(one(f"a{n}") for n in range(7)))
    refused = httpx.Response(status, json={"error": {"code": code, "message": SECRET}})
    # Without a link there is nothing to begin again.
    graph.instead = lambda _: refused
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert not isinstance(failed.value, ResyncRequired) and SECRET not in str(failed.value)
    graph.instead = lambda _: None
    await reader.read(pages)
    assert reader.token is not None
    graph.instead = lambda _: refused
    with pytest.raises(ResyncRequired):
        await reader.read()


@pytest.mark.parametrize("how", ["next", "stored"])
async def test_a_mailbox_that_is_gone_is_no_link_that_ran_out(
    graph: FakeGraph, either: Any, how: str
) -> None:
    where, reader, one = either
    graph.put(where, one("a"))
    if how == "stored":
        await reader.read()
    said = {"error": {"code": "MailboxNotEnabledForRESTAPI"}}
    graph.instead = lambda _: httpx.Response(404, json=said)
    with pytest.raises(NoMailbox):
        await reader.read()


async def test_an_answer_of_any_size_is_not_read(
    graph: FakeGraph, either: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    where, reader, one = either
    monkeypatch.setattr(client, "MOST_BYTES", 20_000)
    graph.put(where, one("a", body={"content": "x" * 30_000}))
    read = 0

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            nonlocal read
            while True:
                read += 1
                yield b" " * 1000

    graph.instead = lambda _: httpx.Response(200, stream=Endless())
    with pytest.raises(client.GraphFailed):
        await reader.read()
    # Three sizes were tried.
    assert read < 70


async def test_an_appointment_of_any_length_stops_no_other(
    graph: FakeGraph, appointments: Reader, mails: Reader
) -> None:
    """A page has one entry then, and nothing is smaller than that."""
    graph.size = 1
    long = appointment("long", body={"contentType": "html", "content": "@"}, attendees=[MAX] * 3000)
    graph.put("calendar", appointment("a"), long, appointment("b"))
    texts = 0

    class Page(httpx.AsyncByteStream):
        def __init__(self, before: bytes, after: bytes) -> None:
            self.before, self.after = before, after

        async def __aiter__(self) -> Any:
            nonlocal texts
            texts += 1
            yield self.before
            for _ in range(800):
                # 50 MB, and no part ends where a character or an escape does.
                yield (b'<p>\\"\\u00fc\\\\' + "ü".encode()) * 5000
            yield self.after

    def instead(request: httpx.Request) -> httpx.Response | None:
        if not request.url.path.endswith("/calendarView/delta"):
            return None
        graph.instead = lambda _: None
        said = graph(request).content
        graph.instead = instead
        before, at_sign, after = said.partition(b'"@"')
        if not at_sign:
            return None
        return httpx.Response(200, stream=Page(before + b'"', b'"' + after))

    graph.instead = instead
    tracemalloc.start()
    try:
        await appointments.read()
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert sorted(appointments.entries) == ["a", "b", "long"] and texts == 1
    assert appointments.entries["long"].title == "About long"
    assert len(appointments.entries["long"].people) == 250
    assert most < 15_000_000


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 10**6])
async def test_what_is_kept_of_an_answer_is_the_same_json(size: int) -> None:
    odd = 'a"b\\c\\\\"ü\u20ac\U0001f600\n[{,}]'
    entry = {"id": "1", "subject": odd, "n": [1, -2.5e3, True, None, {"x": []}], odd: {}}
    whole = {"value": [entry, {}, {"id": "2"}], "@odata.nextLink": "x" * 50_000}
    for ascii_only in (True, False):
        said = json.dumps(whole, ensure_ascii=ascii_only).encode()
        kept = answer.Kept(3)
        for start in range(0, len(said), size):
            kept.feed(said[start : start + size])
        assert json.loads(bytes(kept.kept)) == whole


@pytest.mark.parametrize("shift", range(7))
@pytest.mark.parametrize("ascii_only", [True, False])
async def test_a_long_text_or_list_is_cut_where_it_can_be(shift: int, ascii_only: bool) -> None:
    text, many = "x" * shift + "ü\U0001f600\\" * 5000, [{"n": "y" * 50, "in": [{}]}] * 9000
    entry = {"id": "1", "subject": text, "to": many, "place": {"a": 1, "b": 2}, "end": "z"}
    said = json.dumps({"value": [entry, {"id": "2", "to": [1, 2]}]}, ensure_ascii=ascii_only)
    kept = answer.Kept(3)
    for start in range(0, len(said.encode()), 1000):
        kept.feed(said.encode()[start : start + 1000])
    assert len(kept.kept) < 220_000
    first, second = json.loads(bytes(kept.kept))["value"]
    assert text.startswith(first["subject"].encode("utf-8", "ignore").decode())
    assert len(first["subject"]) > 1000 and first["end"] == "z"
    assert 1000 < len(first["to"]) < 9000 and first["to"] == many[: len(first["to"])]
    assert second == {"id": "2", "to": [1, 2]}


async def test_a_page_that_is_still_long_is_asked_for_in_smaller_ones(
    graph: FakeGraph, either: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    where, reader, one = either
    monkeypatch.setattr(client, "MOST_BYTES", 20_000)
    graph.put(where, *(one(f"a{n}", subject="x" * 3000) for n in range(12)))

    def sized(request: httpx.Request) -> None:
        graph.size = int(request.headers["Prefer"].rpartition("maxpagesize=")[2])

    graph.instead = sized
    await reader.read()
    assert len(reader.entries) == 12


async def test_a_trace_says_what_kind_of_request_it_was_and_no_more(
    graph: FakeGraph, either: Any
) -> None:
    from opentelemetry import trace
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    where, reader, one = either
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with pytest.MonkeyPatch.context() as patched:

        async def answered(_: Any, request: httpx.Request) -> httpx.Response:
            return graph(request)

        # What is traced is the transport to the network, so it has to be that one.
        patched.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answered)
        oauth_http.set_transport_override(httpx.AsyncHTTPTransport())
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
        try:
            patched.setattr(trace, "get_tracer", lambda *a, **k: provider.get_tracer("t"))
            graph.put(where, one("a"))
            await reader.read()
            graph.log[where].append({"id": "a", "subject": SECRET})
            await reader.read()
            graph.instead = lambda _: httpx.Response(500, json={"error": {"code": "Down"}})
            with pytest.raises(client.GraphFailed):
                await reader.read()
        finally:
            HTTPXClientInstrumentor().uninstrument()
    spans = exporter.get_finished_spans()
    assert {span.name for span in spans} == {"own.graph.page", "own.graph.one"}
    said = " ".join(span.to_json() for span in spans)
    for word in ("graph.microsoft.com", "deltatoken", "/me/", TOKEN, SECRET):
        assert word not in said


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("said", ["17", "date", "", "soon"])
async def test_a_pause_is_asked_of_core_and_not_waited_for(
    graph: FakeGraph, either: Any, status: int, said: str
) -> None:
    _, reader, _ = either
    until = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=17)
    headers = {"Retry-After": f"{until:%a, %d %b %Y %H:%M:%S} GMT" if said == "date" else said}
    graph.instead = lambda _: httpx.Response(status, headers=headers, json={"error": {}})
    with pytest.raises(Busy) as busy:
        await reader.read()
    assert len(graph.requests) == 1
    if said in ("17", "date"):
        assert busy.value.retry_after_s == pytest.approx(17, abs=2)
    else:
        assert busy.value.retry_after_s is None


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (401, "InvalidAuthenticationToken", LoginRefused),
        (403, "ErrorAccessDenied", ScopeMissing),
        (404, "MailboxNotEnabledForRESTAPI", NoMailbox),
        (403, "MailboxNotSupportedForRESTAPI", NoMailbox),
    ],
)
async def test_a_login_that_does_not_do(
    graph: FakeGraph, either: Any, status: int, code: str, error: type[Exception]
) -> None:
    _, reader, _ = either
    said = {"error": {"code": code, "message": SECRET}}
    graph.instead = lambda _: httpx.Response(status, json=said)
    with pytest.raises(error):
        await reader.read()


async def test_an_error_does_not_quote_graph(graph: FakeGraph, either: Any) -> None:
    _, reader, _ = either
    said = {"error": {"code": f"{SECRET} {TOKEN}", "message": SECRET}}
    graph.instead = lambda _: httpx.Response(500, json=said, headers={"x": SECRET})
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert str(failed.value) == "500"
    graph.instead = lambda _: httpx.Response(302, headers={"Location": "https://evil.example"})
    with pytest.raises(Exception) as failed:
        await reader.read()
    assert str(failed.value) == "302"


@pytest.mark.parametrize(
    "host",
    [
        "https://evil.example",
        "http://graph.microsoft.com",
        "https://graph.microsoft.com@evil.example",
        "https://graph.microsoft.com.evil.example",
        "https://graph.microsoft.com:444",
    ],
)
@pytest.mark.parametrize("size", [1, 100])
async def test_a_link_to_elsewhere_is_not_followed(
    graph: FakeGraph, either: Any, host: str, size: int
) -> None:
    where, reader, one = either
    graph.size, graph.host = size, host
    graph.put(where, one("a"), one("b"))
    with pytest.raises(Exception, match="leads elsewhere"):
        await reader.read()
    # Nor is one that was stored.
    assert reader.token is None
    graph.requests.clear()
    link = f"{host}{DELTA[where]}?$deltatoken=0"
    reader.token = {"link": link, where: {"changes": link}}
    with pytest.raises(Exception, match="leads elsewhere"):
        await reader.read()
    assert graph.requests == []


# ------------------------------------------------------------------------- the chats

EVA = "eva@kunde.example"


def member(who: str, mail: str | None = None, name: str | None = None) -> dict[str, Any]:
    return {
        "@odata.type": "#microsoft.graph.aadUserConversationMember",
        "id": f"MCMj-{who}",
        "roles": [],
        "displayName": name or who.title(),
        "userId": who,
        "email": mail or f"{who}@kunde.example",
        "visibleHistoryStartDateTime": "0001-01-01T00:00:00Z",
    }


#: Her address there is another one than that of her login.
MYSELF = member("me-1", "ada.lovelace@alias.example", "Ada")


def conversation(there: str, written: str | None = at(10), **fields: Any) -> dict[str, Any]:
    preview = {
        "id": "1622853091207",
        "createdDateTime": written,
        "isDeleted": False,
        "messageType": "message",
        "body": {"contentType": "text", "content": f"{SECRET} salary"},
        "from": {"user": {"id": "eva", "displayName": SECRET}},
        "eventDetail": {"chatDisplayName": SECRET, "members": [{"displayName": SECRET}]},
    }
    return {
        "id": there,
        "topic": None,
        "chatType": "oneOnOne",
        "createdDateTime": "2020-12-04T23:10:28.51Z",
        "lastUpdatedDateTime": "2020-12-04T23:10:36.925Z",
        "webUrl": f"https://teams.microsoft.com/l/chat/{there}/0",
        "viewpoint": {"isHidden": False, "lastMessageReadDateTime": "0001-01-01T00:00:00Z"},
        "isHiddenForAllMembers": False,
        "members": [MYSELF, member("eva")],
        "lastMessagePreview": preview if written is not None else None,
        **fields,
    }


def group(there: str, *who: str, **fields: Any) -> dict[str, Any]:
    members = [MYSELF, *map(member, who)]
    return conversation(there, **{"chatType": "group", "members": members, **fields})


@pytest.fixture
def talks(monkeypatch: pytest.MonkeyPatch) -> Reader:
    monkeypatch.setattr(chats, "APART_S", 0.0)
    return Reader(chats.Chats())


def asked(graph: FakeGraph, what: str) -> int:
    return len([path for path in graph.paths() if path.endswith(what)])


async def test_a_chat_with_one_person(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [conversation("a", "2027-01-10T09:00:00.293Z")]
    await talks.read()
    assert talks.entries == {
        "a": OwnChange(
            there="a",
            kind="chat",
            title="",
            starts_at=dt.datetime(2027, 1, 10, 9, 0, 0, 293000, tzinfo=dt.UTC),
            url="https://teams.microsoft.com/l/chat/a/0",
            people=[Participant(EVA, "Eva", "with")],
        )
    }
    assert asked(graph, "/me/chats") == 1 and asked(graph, "/members") == 0


async def test_a_group_with_and_without_a_topic(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [group("a", "eva", "max", topic="Fair"), group("b", "eva", "max")]
    await talks.read()
    assert {there: one.title for there, one in talks.entries.items()} == {"a": "Fair", "b": ""}
    for one in talks.entries.values():
        assert [(who.name, who.role) for who in one.people] == [("Eva", "with"), ("Max", "with")]


@pytest.mark.parametrize(
    "left_out",
    [
        {"chatType": "meeting"},
        {"chatType": "unknownFutureValue"},
        {"viewpoint": {"isHidden": True}},
        {"isHiddenForAllMembers": True},
    ],
)
async def test_what_is_no_chat_to_be_shown(
    graph: FakeGraph, talks: Reader, left_out: dict[str, Any]
) -> None:
    graph.chats = [conversation("a"), group("b", "eva", **left_out)]
    await talks.read()
    assert set(talks.entries) == {"a"}


async def test_one_that_is_long_silent_ends_the_reading(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [
        *(conversation(f"a{n}") for n in range(chats.PAGE_SIZE - 1)),
        conversation("last", "2026-10-13T09:00:00Z"),
        *(conversation(f"old{n}", "2026-10-13T08:59:59Z") for n in range(100)),
    ]
    await talks.read()
    assert len(talks.entries) == chats.PAGE_SIZE and "last" in talks.entries
    # The page with the first silent one is the last, but for a look at what came meanwhile.
    assert asked(graph, "/me/chats") == 3


async def test_oneself_is_left_out_by_id_and_nobody_else(graph: FakeGraph, talks: Reader) -> None:
    """Under an alias, and beside somebody with the address of the login."""
    namesake = member("other", LOGIN.account, "Ada")
    graph.chats = [group("a", "eva", members=[MYSELF, namesake, member("eva")])]
    await talks.read()
    assert [who.mail for who in talks.entries["a"].people] == [LOGIN.account, EVA]


async def test_a_group_of_forty_has_all_of_them(graph: FakeGraph, talks: Reader) -> None:
    """Graph hands over 25 members in one answer, of whatever chats."""
    graph.size = 30
    graph.chats = [
        conversation("first", at(11)),
        group("big", *(f"p{n}" for n in range(40)), lastMessagePreview={"createdDateTime": at(10)}),
        # Nothing is left for these.
        group("small", "eva", "max", lastMessagePreview={"createdDateTime": at(9)}),
        conversation("one", at(8)),
    ]
    await talks.read()
    found = {there: {who.name for who in one.people} for there, one in talks.entries.items()}
    assert found["big"] == {f"P{n}" for n in range(40)}
    assert found["small"] == {"Eva", "Max"} and found["one"] == found["first"] == {"Eva"}
    asked_of = [path.split("/")[3] for path in graph.paths() if path.endswith("/members")]
    # That of two people is whole, so it is not asked about.
    assert asked_of == ["big", "big", "small", "one"]


async def test_a_group_whose_members_are_not_told_is_left_out(
    graph: FakeGraph, talks: Reader, caplog: pytest.LogCaptureFixture
) -> None:
    """Rather than told as if those Graph named were all."""
    graph.chats = [group("big", *(f"p{n}" for n in range(40))), conversation("a", at(9))]

    def instead(request: httpx.Request) -> httpx.Response | None:
        if not request.url.path.endswith("/members") or "big" not in request.url.path:
            return None
        return httpx.Response(403, json={"error": {"code": "Forbidden", "message": SECRET}})

    graph.instead = instead
    await talks.read()
    assert set(talks.entries) == {"a"}
    assert "1 chats" in caplog.text and "big" not in caplog.text


def refused(status: int, *of: str, code: str = "Forbidden") -> Callable[..., Any]:
    """Asked for the members of these, or of any."""

    def instead(request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if not path.endswith("/members") or (of and path.split("/")[-2] not in of):
            return None
        return httpx.Response(status, json={"error": {"code": code, "message": SECRET}})

    return instead


def many(there: str, **fields: Any) -> dict[str, Any]:
    """More than Graph names in one answer."""
    return group(there, *(f"p{n}" for n in range(40)), **fields)


@pytest.mark.parametrize("status", [400, 402, 418, 500, 502])
async def test_no_chat_is_left_out_for_an_error_that_passes(
    graph: FakeGraph, talks: Reader, status: int
) -> None:
    """Core would take what was not told for gone."""
    graph.chats = [many("big"), many("other")]
    graph.instead = refused(status, "big", code="Down")
    with pytest.raises(client.GraphFailed):
        await talks.read()


async def test_a_chat_that_is_gone_while_it_is_listed(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [many("big"), many("other")]
    graph.instead = refused(404, "big", code="NotFound")
    await talks.read()
    assert set(talks.entries) == {"other"}


@pytest.mark.parametrize("pages", [1, 2])
async def test_all_that_are_asked_about_refused_is_no_good_reading(
    graph: FakeGraph, talks: Reader, pages: int
) -> None:
    """On whichever page they are. It begins anew then."""
    silent = [conversation(f"a{n:02}") for n in range(chats.PAGE_SIZE * (pages - 1))]
    graph.chats = [*silent, many("big", lastMessagePreview={"createdDateTime": at(9)})]
    graph.instead = refused(403)
    with pytest.raises(ResyncRequired):
        await talks.read()
    # One that answers is enough, also on an earlier page.
    talks.token = None
    first = many("first", lastMessagePreview={"createdDateTime": at(11, 8)})
    graph.chats = [first, *graph.chats]
    graph.instead = refused(403, "big")
    await talks.read()
    assert "first" in talks.entries and "big" not in talks.entries


async def test_what_else_was_read_comes_through_beside_a_group_that_is_refused(
    graph: FakeGraph, talks: Reader
) -> None:
    graph.chats = [conversation("a"), many("big", lastMessagePreview={"createdDateTime": at(9)})]
    graph.instead = refused(403)
    with pytest.raises(ResyncRequired):
        await talks.read()
    # Core stores what came before a token, and does not take that for progress.
    assert set(talks.entries) == {"a"} and isinstance(talks.said[-1], OwnToken)
    assert not talks.said[-1].is_progress


async def test_members_on_too_many_pages_are_not_told_as_all(
    graph: FakeGraph, talks: Reader
) -> None:
    graph.size = 1
    graph.chats = [many("big")]
    with pytest.raises(client.GraphFailed):
        await talks.read()
    assert talks.entries == {}
    assert asked(graph, "/members") < 40


@pytest.mark.parametrize("kind", ["group", "oneOnOne"])
@pytest.mark.parametrize("none", [None, []])
async def test_a_chat_that_comes_without_members_is_asked_about(
    graph: FakeGraph, talks: Reader, none: Any, kind: str
) -> None:
    graph.chats = [group("a", "eva", chatType=kind)]
    page = {"value": [{**graph.chats[0], "members": none}]}
    graph.instead = lambda request: (
        httpx.Response(200, json=page) if request.url.path.endswith("/me/chats") else None
    )
    await talks.read()
    assert [who.mail for who in talks.entries["a"].people] == [EVA]


async def test_oneself_is_known_in_any_case(graph: FakeGraph, talks: Reader) -> None:
    graph.me = "ME-1"
    graph.chats = [conversation("a", members=[{**MYSELF, "userId": "Me-1"}, member("eva")])]
    await talks.read()
    assert [who.mail for who in talks.entries["a"].people] == [EVA]


@pytest.mark.parametrize("round_", [1, 2, 3])
async def test_links_that_go_in_a_circle_are_a_failed_reading(
    graph: FakeGraph, talks: Reader, round_: int
) -> None:
    graph.chats = [conversation("a")]
    turn = 0

    def instead(request: httpx.Request) -> httpx.Response | None:
        nonlocal turn
        if not request.url.path.endswith("/me/chats"):
            return None
        turn += 1
        link = f"{GRAPH}/me/chats?$skiptoken={turn % round_}"
        return httpx.Response(200, json={"value": graph.chats, "@odata.nextLink": link})

    graph.instead = instead
    with pytest.raises(ResyncRequired):
        async with asyncio.timeout(5):
            await talks.read()
    assert asked(graph, "/me/chats") <= round_ + 1


@pytest.mark.parametrize("too_many", [False, True])
async def test_of_too_many_chats_the_newest_are_read(
    graph: FakeGraph,
    talks: Reader,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    too_many: bool,
) -> None:
    """Also over many calls, each of which goes on from a token."""
    monkeypatch.setattr(chats, "_MOST_LISTS", 5)
    most = chats.PAGE_SIZE * 5
    when = dt.datetime(2027, 1, 10, tzinfo=dt.UTC)
    graph.chats = [
        conversation(f"a{n:03}", (when - dt.timedelta(minutes=n)).isoformat())
        for n in range(most + (1 if too_many else 0))
    ]
    for _ in range(5):
        await talks.read(pages=1)
    # One that is written in meanwhile is not lost to it.
    graph.chats[-1]["lastMessagePreview"]["createdDateTime"] = at(11)
    await talks.read()
    newest = {f"a{n:03}" for n in range(most)}
    assert set(talks.entries) == newest | {graph.chats[-1]["id"]}
    assert asked(graph, "/me/chats") == 6
    assert (f"newest {most} chats" in caplog.text) is too_many


async def test_a_front_without_an_end_is_a_failed_reading(
    graph: FakeGraph, talks: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chats, "_MOST_LISTS", 5)
    turn = 0

    def instead(request: httpx.Request) -> httpx.Response | None:
        nonlocal turn
        if not request.url.path.endswith("/me/chats"):
            return None
        turn += 1
        link = f"{GRAPH}/me/chats?$skiptoken={turn}"
        said = {"value": [conversation("a")], "@odata.nextLink": link}
        return httpx.Response(200, json=said)

    graph.instead = instead
    with pytest.raises(ResyncRequired):
        await talks.read()
    assert asked(graph, "/me/chats") == 10


HOLDS = ["Chat.ReadBasic", "https://graph.microsoft.com/Chat.Read", "chat.readwrite"]


@pytest.mark.parametrize("scope", HOLDS)
@pytest.mark.parametrize("what", ["/me/chats", "/v1.0/me"])
async def test_a_refusal_though_the_login_has_the_scope_passes(
    graph: FakeGraph, talks: Reader, scope: str, what: str
) -> None:
    graph.instead = lambda request: (
        httpx.Response(403, json={"error": {"code": "Forbidden", "message": SECRET}})
        if request.url.path.endswith(what)
        else None
    )
    talks.login = replace(LOGIN, scopes=("openid", scope))
    with pytest.raises(client.GraphFailed) as failed:
        await talks.read()
    assert str(failed.value) == "403"
    talks.login = replace(LOGIN, scopes=("openid", "Mail.Read", "Chat.ReadBasic.All"))
    with pytest.raises(ScopeMissing):
        await talks.read()


@pytest.mark.parametrize("scope", HOLDS)
async def test_chats_without_a_preview_are_none_where_the_scope_would_tell(
    graph: FakeGraph, talks: Reader, scope: str
) -> None:
    graph.chats = [conversation("a", None)]
    talks.login = replace(LOGIN, scopes=(scope,))
    if scope == "Chat.ReadBasic":
        with pytest.raises(ScopeMissing):
            await talks.read()
    else:
        await talks.read()
    assert talks.entries == {}


@pytest.mark.parametrize(
    ("link", "is_told"),
    [
        ("https://teams.microsoft.com/l/chat/19%3Aa/0?tenantId=1", True),
        ("https://teams.cloud.microsoft/l/chat/a/0", True),
        ("https://teams.live.com/l/chat/a/0", True),
        ("https://TEAMS.microsoft.com/l/chat/a/0", True),
        ("https://evil.example/x", False),
        ("https://teams.microsoft.com@evil.example/", False),
        ("https://ada:x@teams.microsoft.com/", False),
        ("https://teams.microsoft.com:444/", False),
        ("https://teams.microsoft.com.evil.example/", False),
        ("https://evil.example\\@teams.microsoft.com/", False),
        ("https://[teams.microsoft.com/", False),
        ("http://teams.microsoft.com/", False),
        ("javascript://teams.microsoft.com/%0aalert(1)", False),
        (7, False),
    ],
)
async def test_a_link_leads_to_teams_or_is_dropped(
    graph: FakeGraph, talks: Reader, link: Any, is_told: bool
) -> None:
    graph.chats = [conversation("a", webUrl=link)]
    await talks.read()
    assert talks.entries["a"].url == (link if is_told else None)


async def test_a_page_of_slow_answers_goes_on_within_itself(
    graph: FakeGraph, talks: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chats, "STORE_AFTER_S", 0.0, raising=False)
    graph.chats = [
        many(f"a{n}", lastMessagePreview={"createdDateTime": at(10, 9 - n)}) for n in range(4)
    ]
    # Each call is cut off after the first token, as at the time limit.
    await talks.read(pages=1)
    assert set(talks.entries) == {"a0"}
    # One that is written in meanwhile is told again.
    graph.chats[0]["lastMessagePreview"] = {"createdDateTime": at(10, 12)}
    await talks.read(pages=1)
    assert talks.entries["a0"].starts_at.hour == 12
    for _ in range(3):
        await talks.read(pages=1)
    assert set(talks.entries) == {"a0", "a1", "a2", "a3"}
    asked_of = [path.split("/")[3] for path in graph.paths() if path.endswith("/members")]
    assert asked_of == ["a0", "a0", "a1", "a2", "a3"]
    await talks.read()
    assert asked(graph, "/members") == 5


async def test_all_that_was_stored_of_a_page_is_not_asked_about_again(
    graph: FakeGraph, talks: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chats, "STORE_AFTER_S", 99.0)
    graph.chats = [
        many(f"a{n}", lastMessagePreview={"createdDateTime": at(10, 9 - n)}) for n in range(4)
    ]

    def late(_: httpx.Request) -> None:
        if asked(graph, "/members") == 3:
            monkeypatch.setattr(chats, "STORE_AFTER_S", 0.0)

    graph.instead = late
    await talks.read(pages=1)
    assert set(talks.entries) == {"a0", "a1", "a2"}
    await talks.read()
    assert set(talks.entries) == {"a0", "a1", "a2", "a3"} and asked(graph, "/members") == 4


async def test_page_after_page_and_on_after_a_stop(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [
        conversation(f"a{n:02}", f"2027-01-10T09:{59 - n:02}:00Z")
        for n in range(chats.PAGE_SIZE * 2 + 5)
    ]
    await talks.read(pages=1)
    assert len(talks.entries) == chats.PAGE_SIZE
    await talks.read()
    assert set(talks.entries) == {one["id"] for one in graph.chats}
    # Who the member is is asked once.
    assert asked(graph, "/v1.0/me") == 1


async def test_one_that_is_written_in_meanwhile_is_not_lost(
    graph: FakeGraph, talks: Reader
) -> None:
    """It moves to the front, before where reading has got to."""
    graph.chats = [
        conversation(f"a{n:02}", f"2027-01-10T09:{59 - n:02}:00Z")
        for n in range(chats.PAGE_SIZE + 5)
    ]
    last = graph.chats[-1]
    await talks.read(pages=1)
    assert last["id"] not in talks.entries
    last["lastMessagePreview"]["createdDateTime"] = at(11)
    await talks.read()
    assert talks.entries[last["id"]].starts_at == dt.datetime(2027, 1, 11, 9, tzinfo=dt.UTC)
    assert len(talks.entries) == len(graph.chats)


async def test_no_more_than_one_request_a_second(
    graph: FakeGraph, talks: Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert chats.APART_S == 0.0
    monkeypatch.setattr(chats, "APART_S", 0.05)
    times: list[float] = []
    graph.instead = lambda _: times.append(time.monotonic())  # type: ignore[func-returns-value]
    graph.chats = [group("big", *(f"p{n}" for n in range(40))), group("b", "eva")]
    await talks.read()
    assert len(times) == 4
    assert all(b - a >= 0.045 for a, b in pairwise(times))


async def test_teams_asks_for_a_pause(graph: FakeGraph, talks: Reader) -> None:
    graph.chats = [group("big", *(f"p{n}" for n in range(40)))]
    for where in ("/me/chats", "/members"):

        def instead(request: httpx.Request, where: str = where) -> httpx.Response | None:
            if not request.url.path.endswith(where):
                return None
            return httpx.Response(429, headers={"Retry-After": "17"}, json={"error": {}})

        graph.instead = instead
        with pytest.raises(Busy) as busy:
            await talks.read()
        assert busy.value.retry_after_s == 17


NO_LICENSE = (
    "Failed to get license information for the user. Ensure user has a valid Office365 "
    "license assigned to them."
)


@pytest.mark.parametrize(
    ("status", "code", "said", "error"),
    [
        (403, "Forbidden", NO_LICENSE, NoSuchService),
        # What else is refused, or cannot be said, is not taken for that.
        (403, "Forbidden", "Missing scope permissions on the request.", ScopeMissing),
        (403, "Forbidden", 7, ScopeMissing),
        (404, "NotFound", NO_LICENSE, client.GraphFailed),
        (400, "BadRequest", NO_LICENSE, client.GraphFailed),
        (401, "InvalidAuthenticationToken", "", LoginRefused),
        (500, "UnknownError", "", client.GraphFailed),
    ],
)
async def test_an_account_without_teams(
    graph: FakeGraph, talks: Reader, status: int, code: str, said: Any, error: type[Exception]
) -> None:
    refused = {"error": {"code": code, "message": said}}

    def instead(request: httpx.Request) -> httpx.Response | None:
        chat = request.url.path.endswith("/me/chats")
        return httpx.Response(status, json=refused) if chat else None

    graph.instead = instead
    with pytest.raises(Exception) as failed:
        await talks.read()
    assert type(failed.value) is error or (
        error is client.GraphFailed and isinstance(failed.value, error)
    )
    assert "license" not in str(failed.value)


async def test_a_mailbox_does_not_know_that_there_is_no_teams(
    graph: FakeGraph, mails: Reader
) -> None:
    refused = {"error": {"code": "Forbidden", "message": NO_LICENSE}}
    graph.instead = lambda _: httpx.Response(403, json=refused)
    with pytest.raises(ScopeMissing):
        await mails.read()


@pytest.mark.parametrize("preview", [None, {"body": {"content": SECRET}}, "left away"])
async def test_a_scope_that_does_not_give_the_time(
    graph: FakeGraph, talks: Reader, preview: Any
) -> None:
    none = [conversation(f"a{n}", lastMessagePreview=preview) for n in range(chats.PAGE_SIZE + 1)]
    if preview == "left away":
        for one in none:
            del one["lastMessagePreview"]
    graph.chats = none
    with pytest.raises(ScopeMissing):
        await talks.read()
    assert talks.entries == {}
    # Nothing written yet in some is no fault, on whichever page they are.
    talks.token = None
    graph.chats = [*none, conversation("b")]
    await talks.read()
    assert set(talks.entries) == {"b"}


async def test_no_chats_at_all_is_a_good_reading(graph: FakeGraph, talks: Reader) -> None:
    await talks.read()
    assert talks.entries == {} and asked(graph, "/me/chats") == 1


async def test_an_odd_chat_stops_no_other(
    graph: FakeGraph, talks: Reader, caplog: pytest.LogCaptureFixture
) -> None:
    odd: list[Any] = [
        conversation("", topic=SECRET),
        conversation("time", "soon"),
        conversation("types", topic=7, webUrl="http://x", members=[None, 7, {}], viewpoint=7),
    ]
    graph.chats = [*odd, conversation("a")]
    await talks.read()
    assert set(talks.entries) == {"types", "a"}
    assert (talks.entries["types"].title, talks.entries["types"].url) == ("", None)
    assert "2 chats" in caplog.text and SECRET not in caplog.text


def _held(exc: BaseException | None) -> Iterator[Any]:
    """All that an error leads to: its words, what it came from, and what was at hand
    wherever it passed."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield from (str(exc), repr(exc), exc.args, vars(exc))
        step = exc.__traceback__
        while step is not None:
            if "/capas/microsoft365/own/" in step.tb_frame.f_code.co_filename:
                for value in step.tb_frame.f_locals.values():
                    yield value
                    yield getattr(value, "__dict__", None)
                    yield bytes(value) if isinstance(value, bytearray) else None
            step = step.tb_next
        exc = exc.__cause__ or exc.__context__


@pytest.mark.parametrize("where", ["on the way", "while it is parsed"])
async def test_an_error_at_the_time_limit_does_not_lead_to_the_text(
    graph: FakeGraph, talks: Reader, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    body = json.dumps({"value": [conversation("a")]}).encode()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield body
            if where == "on the way":
                await asyncio.sleep(30)

    if where != "on the way":
        parsed = client._parsed

        def slowly(said: Any, slim: Any) -> Any:
            if slim is not None:
                time.sleep(0.4)
            return parsed(said, slim)

        monkeypatch.setattr(client, "_parsed", slowly)
    graph.instead = lambda request: (
        httpx.Response(200, stream=Slow()) if request.url.path.endswith("/me/chats") else None
    )
    with pytest.raises(TimeoutError) as failed:
        async with asyncio.timeout(0.2):
            await talks.read()
    for value in _held(failed.value):
        assert SECRET not in repr(value), type(value)


@pytest.mark.parametrize(
    "how", ["good", "refused", "no JSON", "cut off", "too long", "no list", "a text"]
)
async def test_no_word_of_a_message_goes_anywhere(
    graph: FakeGraph, talks: Reader, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    """Through the real client and its connection, at every level of its log."""
    import httpcore
    from opentelemetry import trace
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    page = json.dumps({"value": [conversation("a"), group("b", "eva")]})
    said, status = {
        "good": (page, 200),
        "refused": (json.dumps({"error": {"code": "Down", "message": SECRET}}), 500),
        "no JSON": (page[:-3], 200),
        "cut off": (page, 200),
        "too long": (page, 200),
        "no list": (json.dumps({"value": conversation("a")}), 200),
        "a text": (json.dumps({"value": SECRET}), 200),
    }[how]
    me = json.dumps({"id": "ME-1"})
    longer = 9 if how == "cut off" else 0

    def wire(body: str, status: int, longer: int = 0) -> bytes:
        size = len(body.encode()) + longer
        return f"HTTP/1.1 {status} OK\r\nContent-Length: {size}\r\n\r\n{body}".encode()

    # Each request has a connection of its own.
    streams = [[wire(me, 200)], *([[wire(said, status, longer), b""]] * 4)]

    class Network(httpcore.AsyncMockBackend):
        async def connect_tcp(self, *_: Any, **__: Any) -> Any:
            return httpcore.AsyncMockStream(list(streams.pop(0)))

    class Wire(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self._pool = httpcore.AsyncConnectionPool(network_backend=Network([]))
            return await super().handle_async_request(request)

    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore"):
        caplog.set_level(logging.DEBUG, logger=name)
    failed: BaseException | None = None
    with pytest.MonkeyPatch.context() as patched:
        if how == "too long":
            patched.setattr(client, "MOST_BYTES", 900)
        oauth_http.set_transport_override(Wire())
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
        try:
            patched.setattr(trace, "get_tracer", lambda *a, **k: provider.get_tracer("t"))
            await talks.read()
        except Exception as exc:
            failed = exc
        finally:
            HTTPXClientInstrumentor().uninstrument()
    assert (failed is None) is (how == "good")
    if failed is not None:
        assert isinstance(failed, client.GraphFailed)
        for value in _held(failed):
            assert SECRET not in repr(value), type(value)
    else:
        assert set(talks.entries) == {"a", "b"}
    assert "receive_response_body" in caplog.text
    assert SECRET not in caplog.text and "salary" not in caplog.text
    spans = exporter.get_finished_spans()
    assert spans and all(span.name.startswith("own.graph.") for span in spans)
    for word in (SECRET, "graph.microsoft.com", TOKEN):
        assert word not in " ".join(span.to_json() for span in spans)
    assert SECRET not in repr(talks.said) + repr(talks.token)


async def test_core_knows_the_chats() -> None:
    contrib = PluginContributions("microsoft365")
    import_entry_point(str(PLUGIN_ROOT), "own:register")(contrib)  # type: ignore[operator]
    feed = contrib.own_feeds["teams"]
    assert (feed.provider, feed.credential_type) == ("microsoft", None)
    assert feed.when_looked_at and feed.optional
    for one in ("Chat.ReadBasic", "Chat.Read", "https://graph.microsoft.com/Chat.ReadWrite"):
        assert feed.opened_by(["openid", one])
    assert not feed.opened_by(["openid", "Mail.Read", "ChannelMessage.Read.All"])
    for key in ("calendar", "mail"):
        assert not (contrib.own_feeds[key].when_looked_at or contrib.own_feeds[key].optional)


async def test_core_knows_the_feeds() -> None:
    contrib = PluginContributions("microsoft365")
    import_entry_point(str(PLUGIN_ROOT), "own:register")(contrib)  # type: ignore[operator]
    assert set(contrib.own_feeds) == {"calendar", "mail", "teams"}
    both = ["openid", "https://graph.microsoft.com/Mail.Read", "Calendars.ReadWrite"]
    for key, wanted in (("calendar", "Calendars.Read"), ("mail", "Mail.ReadBasic")):
        feed = contrib.own_feeds[key]
        assert (feed.provider, feed.credential_type) == ("microsoft", None)
        assert feed.opened_by([wanted]) and feed.opened_by(both)
        assert not feed.opened_by(["openid", "Files.ReadWrite.All"])
