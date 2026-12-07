"""The calendar tools over CalDAV, reading: which calendars are listed, the
REPORT a listing sends (expanded, UTC range), what an unexpanded recurring
event looks like, event ids that stay inside the account's calendars, free
time, and the set-up hint when no calendar is configured.

The server is `FakeCalDav` (caldav_fake.py) on conftest's `FakeHttps`; the
last tests run against a real Stalwart (`stalwart_server`, skipped without
Docker)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from .caldav_fake import (
    ADDRESS,
    PASSWORD,
    PERSONAL,
    SHARED,
    TASKS,
    USER,
    FakeCalDav,
    calendar_object,
    vevent,
)
from .conftest import AGENT, BRIDGE_ALLOWLIST, Stalwart

BERLIN = ZoneInfo("Europe/Berlin")
FakeHttps = Any


def login(fake: FakeCalDav, **overrides: str) -> dict[str, str]:
    values = {
        "incoming_protocol": "imap",
        "incoming_host": "imap.example.test",
        "incoming_port": "993",
        "incoming_security": "ssl",
        "smtp_host": "smtp.example.test",
        "smtp_port": "465",
        "smtp_security": "ssl",
        "username": USER,
        "password": PASSWORD,
        "from_address": ADDRESS,
        "from_name": "Alice",
        "caldav_url": fake.url(),
        "time_zone": "Europe/Berlin",
        "ca_certificate": fake.server.ca_pem,
    }
    values.update(overrides)
    return values


def loopback(host: str) -> list[str]:
    return ["127.0.0.1"]


@pytest.fixture
def fake(https_server: FakeHttps) -> FakeCalDav:
    return FakeCalDav(https_server)


@pytest.fixture
def account(fake: FakeCalDav, mailbox: ModuleType) -> Any:
    return mailbox.Account.from_fields(login(fake))


@pytest.fixture
def cal_env(fake: FakeCalDav, mailbox: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge's environment for this login, as core sets it; the bridge's
    own guard lets the fake server's loopback name through."""
    values = login(fake)
    for env_name, field in mailbox.ENV_FIELDS.items():
        if field in values:
            monkeypatch.setenv(env_name, values[field])
        else:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv(BRIDGE_ALLOWLIST, "localhost")


def ev_url(fake: FakeCalDav, name: str, collection: str = PERSONAL) -> str:
    return fake.url(collection + name)


# --- calendars ------------------------------------------------------------------------


def test_only_event_calendars_are_listed(calendar: ModuleType, account: Any) -> None:
    found = calendar.list_calendars(account, guard=loopback)
    assert [(c["name"], c["writable"]) for c in found] == [("Personal", True), ("Team", False)]
    assert found[0]["id"].endswith(PERSONAL)
    assert all(TASKS not in c["id"] for c in found)


# --- listing --------------------------------------------------------------------------


def test_a_listing_sends_an_expanded_query_in_utc(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "a.ics",
        calendar_object(vevent("a", ":20261210T090000Z", ":20261210T100000Z", "Standup")),
    )
    result = calendar.list_events(account, start="2026-12-10", end="2026-12-10", guard=loopback)
    reports = fake.requests("REPORT")
    assert {r.path for r in reports} == {PERSONAL, SHARED}
    body = reports[0].body.decode()
    assert "calendar-query" in body
    assert '<c:expand start="20261209T230000Z" end="20261210T230000Z"/>' in body
    assert '<c:time-range start="20261209T230000Z" end="20261210T230000Z"/>' in body
    assert '<c:comp-filter name="VEVENT">' in body
    [event] = result["events"]
    assert event["subject"] == "Standup"
    assert event["start"] == "2026-12-10T10:00:00+01:00"
    assert event["id"] == ev_url(fake, "a.ics")
    assert event["calendar_id"] == fake.url(PERSONAL)
    assert result["time_zone"] == "Europe/Berlin"
    assert result["notes"] == []


def test_expanded_occurrences_get_their_own_ids(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "r.ics", calendar_object(vevent("r", ":20261201T090000Z", ":20261201T093000Z"))
    )
    fake.query_answer[PERSONAL + "r.ics"] = calendar_object(
        vevent(
            "r", ":20261210T090000Z", ":20261210T093000Z", "Daily", "RECURRENCE-ID:20261210T090000Z"
        ),
        vevent(
            "r", ":20261211T090000Z", ":20261211T093000Z", "Daily", "RECURRENCE-ID:20261211T090000Z"
        ),
    )
    result = calendar.list_events(account, start="2026-12-10", end="2026-12-11", guard=loopback)
    ids = [e["id"] for e in result["events"]]
    base = ev_url(fake, "r.ics")
    assert ids == [base + "#20261210T090000Z", base + "#20261211T090000Z"]
    assert all(e["recurring"] for e in result["events"])
    assert result["notes"] == []


def test_an_unexpanded_series_is_shown_once_with_a_note(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "s.ics",
        calendar_object(
            vevent(
                "s",
                ";TZID=Europe/Berlin:20261201T090000",
                ";TZID=Europe/Berlin:20261201T093000",
                "Weekly",
                "RRULE:FREQ=WEEKLY",
            )
        ),
    )
    result = calendar.list_events(account, start="2026-12-10", end="2026-12-11", guard=loopback)
    [event] = result["events"]
    assert event["recurring"] is True and event["start"] == "2026-12-01T09:00:00+01:00"
    assert any("not expanded" in n for n in result["notes"])
    busy = calendar.check_free_busy(
        account, start="2026-12-10T08:00", end="2026-12-10T18:00", guard=loopback
    )
    assert any("not expanded" in n for n in busy["notes"])


def test_windows_time_zones_fall_back_with_a_note(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "w.ics",
        calendar_object(
            vevent(
                "w",
                ";TZID=W. Europe Standard Time:20261210T090000",
                ";TZID=W. Europe Standard Time:20261210T100000",
            )
        ),
    )
    result = calendar.list_events(account, start="2026-12-10", end="2026-12-11", guard=loopback)
    assert result["events"][0]["start"] == "2026-12-10T09:00:00+01:00"
    assert any("IANA" in n for n in result["notes"])


def test_text_filters_and_the_limit_cuts_with_a_note(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    for i in range(5):
        fake.add(
            PERSONAL + f"{i}.ics",
            calendar_object(
                vevent(f"{i}", f":2026121{i}T090000Z", f":2026121{i}T100000Z", f"Review {i}")
            ),
        )
    fake.add(
        PERSONAL + "x.ics",
        calendar_object(vevent("x", ":20261210T120000Z", ":20261210T130000Z", "Lunch")),
    )
    hits = calendar.list_events(
        account, start="2026-12-09", end="2026-12-20", text="review", limit=3, guard=loopback
    )
    assert [e["subject"] for e in hits["events"]] == ["Review 0", "Review 1", "Review 2"]
    assert any("2 more" in n for n in hits["notes"])
    lunch = calendar.list_events(
        account, start="2026-12-09", end="2026-12-20", text="LUNCH", guard=loopback
    )
    assert [e["subject"] for e in lunch["events"]] == ["Lunch"]


def test_a_calendar_id_must_be_one_of_the_calendars(
    calendar: ModuleType, mailbox: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    only = calendar.list_events(
        account, start="2026-12-10", calendar_id=fake.url(SHARED), guard=loopback
    )
    assert only["events"] == []
    assert [r.path for r in fake.requests("REPORT")] == [SHARED]
    for bad in (fake.url(TASKS), fake.url("/dav/cal/bob/personal/"), "personal"):
        with pytest.raises(mailbox.MailError, match="calendar_list_calendars"):
            calendar.list_events(account, start="2026-12-10", calendar_id=bad, guard=loopback)


def test_a_broken_event_is_skipped_with_a_note(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(PERSONAL + "bad.ics", b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nEND:VCALENDAR\r\n")
    fake.add(
        PERSONAL + "ok.ics",
        calendar_object(vevent("ok", ":20261210T090000Z", ":20261210T100000Z")),
    )
    result = calendar.list_events(account, start="2026-12-10", guard=loopback)
    assert [e["subject"] for e in result["events"]] == ["Planning"]
    assert any("could not be read" in n for n in result["notes"])


# --- one event ------------------------------------------------------------------------


def test_get_event_reads_one_event(calendar: ModuleType, account: Any, fake: FakeCalDav) -> None:
    fake.add(
        PERSONAL + "g.ics",
        calendar_object(
            vevent(
                "g",
                ";VALUE=DATE:20261224",
                ";VALUE=DATE:20261225",
                "Christmas",
                "DESCRIPTION:Line one\\nLine two",
                "LOCATION:Home",
                'ORGANIZER;CN="Bob":mailto:bob@example.test',
                f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ADDRESS}",
                'ATTENDEE;CN="Carol";PARTSTAT=TENTATIVE:mailto:CAROL@example.test',
                "TRANSP:TRANSPARENT",
            )
        ),
    )
    event = calendar.get_event(account, ev_url(fake, "g.ics"), guard=loopback)
    assert (event["start"], event["end"], event["all_day"]) == ("2026-12-24", "2026-12-25", True)
    assert event["body"] == "Line one\nLine two"
    assert event["organizer"] == "bob@example.test"
    assert event["my_status"] == "accepted"
    assert {a["email"]: a["status"] for a in event["attendees"]} == {
        ADDRESS: "accepted",
        "carol@example.test": "tentative",
    }
    multiget = fake.requests("REPORT")[-1].body.decode()
    assert "calendar-multiget" in multiget and "/personal/g.ics" in multiget


def test_get_event_reads_an_occurrence_of_a_series(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "d.ics",
        calendar_object(
            vevent("d", ":20261201T090000Z", ":20261201T093000Z", "Daily", "RRULE:FREQ=DAILY"),
            vevent(
                "d",
                ":20261205T110000Z",
                ":20261205T113000Z",
                "Daily (moved)",
                "RECURRENCE-ID:20261205T090000Z",
            ),
        ),
    )
    base = ev_url(fake, "d.ics")
    moved = calendar.get_event(account, base + "#20261205T090000Z", guard=loopback)
    assert moved["subject"] == "Daily (moved)" and moved["start"] == "2026-12-05T12:00:00+01:00"
    plain = calendar.get_event(account, base + "#20261207T090000Z", guard=loopback)
    assert plain["start"] == "2026-12-07T10:00:00+01:00"
    assert plain["end"] == "2026-12-07T10:30:00+01:00"
    assert plain["recurring"] is True and plain["id"] == base + "#20261207T090000Z"


@pytest.mark.parametrize(
    "event_id",
    [
        "/dav/cal/alice/personal/g.ics",  # relative
        "{base}/dav/cal/bob/personal/g.ics",  # another user
        "{base}/dav/cal/alice/personal/../shared/g.ics",
        "{base}/dav/cal/alice/personal/%2e%2e/g.ics",
        "{base}/dav/cal/alice/g.ics",  # the home itself, not a calendar
        "{base}/dav/cal/alice/tasks/g.ics",  # not an event calendar
        "https://evil.example.test/dav/cal/alice/personal/g.ics",
        "{base}/dav/cal/alice/personal/",
        "{base}/dav/cal/alice/personal/g.ics#bad id",
    ],
)
def test_get_event_refuses_an_id_outside_the_calendars(
    calendar: ModuleType, mailbox: ModuleType, account: Any, fake: FakeCalDav, event_id: str
) -> None:
    base = fake.url("").rstrip("/")
    with pytest.raises(mailbox.MailError, match=r"not in one of your calendars|not an event id"):
        calendar.get_event(account, event_id.format(base=base), guard=loopback)
    assert fake.requests("REPORT") == []


def test_a_missing_event_says_so(
    calendar: ModuleType, mailbox: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    with pytest.raises(mailbox.MailError, match="not found"):
        calendar.get_event(account, ev_url(fake, "gone.ics"), guard=loopback)


# --- free/busy ------------------------------------------------------------------------


def test_free_busy_covers_own_calendars_and_others_are_unknown(
    calendar: ModuleType, account: Any, fake: FakeCalDav
) -> None:
    fake.add(
        PERSONAL + "a.ics",
        calendar_object(vevent("a", ":20261210T090000Z", ":20261210T100000Z", "Secret merger")),
    )
    fake.add(
        SHARED + "b.ics",
        calendar_object(
            vevent("b", ":20261210T093000Z", ":20261210T110000Z", "Team sync", "LOCATION:Room 9")
        ),
    )
    result = calendar.check_free_busy(
        account,
        start="2026-12-10T08:00",
        end="2026-12-10T18:00",
        attendees=[ADDRESS, "dora@example.test"],
        duration_minutes=60,
        guard=loopback,
    )
    assert result["busy"] == [
        {"start": "2026-12-10T10:00:00+01:00", "end": "2026-12-10T12:00:00+01:00"}
    ]
    assert result["free"][0] == {
        "start": "2026-12-10T08:00:00+01:00",
        "end": "2026-12-10T10:00:00+01:00",
    }
    assert result["attendees"] == [
        {"email": ADDRESS, "availability": "busy times above"},
        {"email": "dora@example.test", "availability": "unknown"},
    ]
    assert any("dora@example.test" in n for n in result["notes"])
    text = json.dumps(result)
    assert "Secret" not in text and "Team sync" not in text and "Room 9" not in text


# --- the tools ------------------------------------------------------------------------


async def test_the_tools_read_the_calendar(
    tools: ModuleType, fake: FakeCalDav, cal_env: None
) -> None:
    fake.add(
        PERSONAL + "t.ics",
        calendar_object(vevent("t", ":20261210T090000Z", ":20261210T100000Z", "Tool test")),
    )
    handlers = tools.CALL_HANDLERS
    calendars = await handlers["calendar_list_calendars"]({})
    assert [c["name"] for c in calendars] == ["Personal", "Team"]
    listed = await handlers["calendar_list_events"](
        {"start": "2026-12-10T00:00", "end": "2026-12-11T00:00"}
    )
    [event] = listed["events"]
    got = await handlers["calendar_get_event"]({"eventId": event["id"]})
    assert got["subject"] == "Tool test"
    busy = await handlers["calendar_check_free_busy"](
        {"start": "2026-12-10T08:00", "end": "2026-12-10T18:00", "duration_minutes": 30}
    )
    assert busy["busy"] == [
        {"start": "2026-12-10T10:00:00+01:00", "end": "2026-12-10T11:00:00+01:00"}
    ]


CALENDAR_CALLS: dict[str, dict[str, Any]] = {
    "calendar_list_calendars": {},
    "calendar_list_events": {"start": "2026-12-10"},
    "calendar_get_event": {"eventId": "https://dav.example.test/a.ics"},
    "calendar_check_free_busy": {"start": "2026-12-10T08:00", "end": "2026-12-10T18:00"},
}


def test_every_calendar_tool_is_offered(tools: ModuleType) -> None:
    names = {t.name for t in tools.TOOLS if t.name.startswith("calendar_")}
    assert names == set(CALENDAR_CALLS)
    assert names <= set(tools.CALL_HANDLERS)


@pytest.mark.parametrize("name", sorted(CALENDAR_CALLS))
async def test_without_a_calendar_every_tool_says_how_to_set_one_up(
    tools: ModuleType,
    mailbox: ModuleType,
    fake: FakeCalDav,
    cal_env: None,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.delenv("MAIL_CALDAV_URL")
    with pytest.raises(mailbox.MailError, match="CalDAV URL") as caught:
        await tools.CALL_HANDLERS[name](dict(CALENDAR_CALLS[name]))
    assert "login" in str(caught.value)
    assert fake.server.requests == []


# --- a real server --------------------------------------------------------------------


def stalwart_account(mailbox: ModuleType, stalwart: Stalwart, **overrides: str) -> Any:
    return mailbox.Account.from_fields(
        stalwart.fields(AGENT, caldav_url=stalwart.base, time_zone="Europe/Berlin", **overrides)
    )


def stalwart_put(dav: ModuleType, account: Any, data: bytes) -> str:
    web = dav.client_for(account, "calendar", None)
    home = dav.discover(web, account.caldav_url, "calendar")
    collection = next(c for c in home.collections if "VEVENT" in c.components and c.writable)
    url = f"{collection.href}{uuid.uuid4().hex}.ics"
    dav.put(web, url, data, etag=None, create=True)
    return url


def test_stalwart_lists_reads_and_expands(
    stalwart: Stalwart, calendar: ModuleType, dav: ModuleType, mailbox: ModuleType
) -> None:
    account = stalwart_account(mailbox, stalwart)
    day = datetime(2027, 3, 3, 9, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 300)
    stamp = day.strftime("%Y%m%dT%H%M%SZ")
    later = (day + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    single = stalwart_put(
        dav,
        account,
        calendar_object(vevent(uuid.uuid4().hex, f":{stamp}", f":{later}", "Stalwart single")),
    )
    series = stalwart_put(
        dav,
        account,
        calendar_object(
            vevent(
                uuid.uuid4().hex,
                f":{stamp}",
                f":{later}",
                "Stalwart daily",
                "RRULE:FREQ=DAILY;COUNT=5",
            )
        ),
    )
    names = [c["name"] for c in calendar.list_calendars(account)]
    assert names
    result = calendar.list_events(
        account,
        start=day.date().isoformat(),
        end=(day + timedelta(days=2)).date().isoformat(),
    )
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for event in result["events"]:
        by_subject.setdefault(event["subject"], []).append(event)
    assert [e["id"] for e in by_subject["Stalwart single"]] == [single]
    daily = by_subject["Stalwart daily"]
    if any("not expanded" in n for n in result["notes"]):
        assert len(daily) == 1 and daily[0]["recurring"]
    else:
        # Expanded by the server: the occurrences in range, each with its id.
        assert len(daily) == 3, daily
        assert all(e["id"].startswith(series + "#") for e in daily)
    got = calendar.get_event(account, daily[-1]["id"])
    assert got["subject"] == "Stalwart daily" and got["recurring"] is True
    assert calendar.get_event(account, single)["subject"] == "Stalwart single"
    busy = calendar.check_free_busy(
        account,
        start=day.isoformat(),
        end=(day + timedelta(hours=3)).isoformat(),
        duration_minutes=60,
    )
    assert busy["busy"] and busy["free"]
    assert "Stalwart" not in json.dumps(busy)
