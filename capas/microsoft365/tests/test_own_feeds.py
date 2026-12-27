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
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from oc8.capas.contributions import PluginContributions
from oc8.capas.loader import import_entry_point
from oc8.oauth import http as oauth_http
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoMailbox,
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
        self.window = WINDOW
        self.token: dict[str, Any] | None = None
        self.entries: dict[str, OwnChange] = {}
        self.said: list[Any] = []

    async def read(self, pages: int | None = None) -> None:
        """Up to date, or until so many tokens came."""
        stream = self.feed.changes(LOGIN, self.token, self.window)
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


async def test_core_knows_the_feeds() -> None:
    contrib = PluginContributions("microsoft365")
    import_entry_point(str(PLUGIN_ROOT), "own:register")(contrib)  # type: ignore[operator]
    assert set(contrib.own_feeds) == {"calendar", "mail"}
    both = ["openid", "https://graph.microsoft.com/Mail.Read", "Calendars.ReadWrite"]
    for key, wanted in (("calendar", "Calendars.Read"), ("mail", "Mail.ReadBasic")):
        feed = contrib.own_feeds[key]
        assert (feed.provider, feed.credential_type) == ("microsoft", None)
        assert feed.opened_by([wanted]) and feed.opened_by(both)
        assert not feed.opened_by(["openid", "Files.ReadWrite.All"])
