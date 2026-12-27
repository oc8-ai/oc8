"""The feeds of a member's own calendar and mails (own/) against a Microsoft Graph that is
not there, behind core's transport seam (`oc8.oauth.http`)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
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
            return self._answer(self.instances[there], query)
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
                    one["receivedDateTime"] >= when
                    if how == "ge"
                    else one["receivedDateTime"] <= when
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
        self.token: dict[str, Any] | None = None
        self.entries: dict[str, OwnChange] = {}
        self.said: list[Any] = []

    async def read(self, pages: int | None = None) -> None:
        """Up to date, or until so many tokens came."""
        stream = self.feed.changes(LOGIN, self.token, WINDOW)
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
