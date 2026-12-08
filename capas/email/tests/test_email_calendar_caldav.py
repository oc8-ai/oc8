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
    PERSONAL,
    SHARED,
    TASKS,
    FakeCalDav,
    calendar_object,
    loopback,
    vevent,
)
from .conftest import AGENT, Stalwart

BERLIN = ZoneInfo("Europe/Berlin")


def ev_url(caldav: FakeCalDav, name: str, collection: str = PERSONAL) -> str:
    return caldav.url(collection + name)


# --- calendars ------------------------------------------------------------------------


def test_only_event_calendars_are_listed(calendar: ModuleType, cal_account: Any) -> None:
    found = calendar.list_calendars(cal_account, guard=loopback)
    assert [(c["name"], c["writable"]) for c in found] == [("Personal", True), ("Team", False)]
    assert found[0]["id"].endswith(PERSONAL)
    assert all(TASKS not in c["id"] for c in found)


# --- listing --------------------------------------------------------------------------


def test_a_listing_sends_an_expanded_query_in_utc(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "a.ics",
        calendar_object(vevent("a", ":20261210T090000Z", ":20261210T100000Z", "Standup")),
    )
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-10", guard=loopback)
    reports = caldav.requests("REPORT")
    assert {r.path for r in reports} == {PERSONAL, SHARED}
    body = reports[0].body.decode()
    assert "calendar-query" in body
    assert '<c:expand start="20261209T230000Z" end="20261210T230000Z"/>' in body
    assert '<c:time-range start="20261209T230000Z" end="20261210T230000Z"/>' in body
    assert '<c:comp-filter name="VEVENT">' in body
    [event] = result["events"]
    assert event["subject"] == "Standup"
    assert event["start"] == "2026-12-10T10:00:00+01:00"
    assert event["id"] == ev_url(caldav, "a.ics")
    assert event["calendar_id"] == caldav.url(PERSONAL)
    assert result["time_zone"] == "Europe/Berlin"
    assert result["notes"] == []


def test_expanded_occurrences_get_their_own_ids(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "r.ics", calendar_object(vevent("r", ":20261201T090000Z", ":20261201T093000Z"))
    )
    caldav.query_answer[PERSONAL + "r.ics"] = calendar_object(
        vevent(
            "r", ":20261210T090000Z", ":20261210T093000Z", "Daily", "RECURRENCE-ID:20261210T090000Z"
        ),
        vevent(
            "r", ":20261211T090000Z", ":20261211T093000Z", "Daily", "RECURRENCE-ID:20261211T090000Z"
        ),
    )
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-11", guard=loopback)
    ids = [e["id"] for e in result["events"]]
    base = ev_url(caldav, "r.ics")
    assert ids == [base + "#20261210T090000Z", base + "#20261211T090000Z"]
    assert all(e["recurring"] for e in result["events"])
    assert result["notes"] == []


def test_an_unexpanded_series_is_shown_once_with_a_note(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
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
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-11", guard=loopback)
    [event] = result["events"]
    assert event["recurring"] is True and event["start"] == "2026-12-01T09:00:00+01:00"
    assert any("not expanded" in n for n in result["notes"])
    busy = calendar.check_free_busy(
        cal_account, start="2026-12-10T08:00", end="2026-12-10T18:00", guard=loopback
    )
    assert any("not expanded" in n for n in busy["notes"])


def test_windows_time_zones_fall_back_with_a_note(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "w.ics",
        calendar_object(
            vevent(
                "w",
                ";TZID=W. Europe Standard Time:20261210T090000",
                ";TZID=W. Europe Standard Time:20261210T100000",
            )
        ),
    )
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-11", guard=loopback)
    assert result["events"][0]["start"] == "2026-12-10T09:00:00+01:00"
    assert any("IANA" in n for n in result["notes"])


def test_text_filters_and_the_limit_cuts_with_a_note(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    for i in range(5):
        caldav.add(
            PERSONAL + f"{i}.ics",
            calendar_object(
                vevent(f"{i}", f":2026121{i}T090000Z", f":2026121{i}T100000Z", f"Review {i}")
            ),
        )
    caldav.add(
        PERSONAL + "x.ics",
        calendar_object(vevent("x", ":20261210T120000Z", ":20261210T130000Z", "Lunch")),
    )
    hits = calendar.list_events(
        cal_account, start="2026-12-09", end="2026-12-20", text="review", limit=3, guard=loopback
    )
    assert [e["subject"] for e in hits["events"]] == ["Review 0", "Review 1", "Review 2"]
    assert any("2 more" in n for n in hits["notes"])
    lunch = calendar.list_events(
        cal_account, start="2026-12-09", end="2026-12-20", text="LUNCH", guard=loopback
    )
    assert [e["subject"] for e in lunch["events"]] == ["Lunch"]


def test_a_calendar_id_must_be_one_of_the_calendars(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    only = calendar.list_events(
        cal_account, start="2026-12-10", calendar_id=caldav.url(SHARED), guard=loopback
    )
    assert only["events"] == []
    assert [r.path for r in caldav.requests("REPORT")] == [SHARED]
    for bad in (caldav.url(TASKS), caldav.url("/dav/cal/bob/personal/"), "personal"):
        with pytest.raises(mailbox.MailError, match="calendar_list_calendars"):
            calendar.list_events(cal_account, start="2026-12-10", calendar_id=bad, guard=loopback)


def test_a_broken_event_is_skipped_with_a_note(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "bad.ics", b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nEND:VCALENDAR\r\n")
    caldav.add(
        PERSONAL + "ok.ics",
        calendar_object(vevent("ok", ":20261210T090000Z", ":20261210T100000Z")),
    )
    result = calendar.list_events(cal_account, start="2026-12-10", guard=loopback)
    assert [e["subject"] for e in result["events"]] == ["Planning"]
    assert any("could not be read" in n for n in result["notes"])


# --- one event ------------------------------------------------------------------------


def test_get_event_reads_one_event(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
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
    event = calendar.get_event(cal_account, ev_url(caldav, "g.ics"), guard=loopback)
    assert (event["start"], event["end"], event["all_day"]) == ("2026-12-24", "2026-12-25", True)
    assert event["body"] == "Line one\nLine two"
    assert event["organizer"] == "bob@example.test"
    assert event["my_status"] == "accepted"
    assert {a["email"]: a["status"] for a in event["attendees"]} == {
        ADDRESS: "accepted",
        "carol@example.test": "tentative",
    }
    multiget = caldav.requests("REPORT")[-1].body.decode()
    assert "calendar-multiget" in multiget and "/personal/g.ics" in multiget


#: Right-to-left override, the tag character "A" and a control character:
#: CSI (C1), as XML 1.0, which carries calendar data, takes no BEL.
SNEAKY = "\u202e\U000e0041\x9b"


def test_the_servers_text_is_cleaned_of_hidden_and_control_characters(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.personal_name = f"Per{SNEAKY}sonal"
    caldav.add(
        PERSONAL + "s.ics",
        calendar_object(
            vevent(
                "s",
                ":20261210T100000Z",
                ":20261210T110000Z",
                f"Kick{SNEAKY}off",
                f"DESCRIPTION:Line{SNEAKY} one\\nLine two",
                f"LOCATION:Room{SNEAKY} 1",
                f'ATTENDEE;CN="Ca{SNEAKY}rol";PARTSTAT=TENTATIVE:mailto:carol@example.test',
                f"ATTENDEE;CN=Hall:urn:uuid:hall{SNEAKY}-1",
            )
        ),
    )
    got = calendar.get_event(cal_account, ev_url(caldav, "s.ics"), guard=loopback)
    listed = calendar.list_calendars(cal_account, guard=loopback)
    shown = json.dumps([got, listed], ensure_ascii=False)
    for char in SNEAKY:
        assert char not in shown, repr(char)
    assert got["subject"] == "Kick off"
    assert got["body"] == "Line one\nLine two"
    assert got["attendees"][0]["name"] == "Ca rol"
    assert got["resources"] == ["Hall <urn:uuid:hall -1>"]
    assert listed[0]["name"] == "Per sonal"


def test_an_event_href_with_a_hidden_character_is_skipped_and_refused(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "a.ics", calendar_object(vevent("a", ":20261210T100000Z",
               ":20261210T110000Z", "Plain")))  # fmt: skip
    caldav.add(PERSONAL + "b\u202e.ics", calendar_object(vevent("b", ":20261210T120000Z",
               ":20261210T130000Z", "Odd")))  # fmt: skip
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-11", guard=loopback)
    assert [e["subject"] for e in result["events"]] == ["Plain"]
    assert "1 event(s) could not be read and are left out." in result["notes"]
    for odd in ("b\u202e.ics", "b%E2%80%AE.ics"):
        with pytest.raises(mailbox.MailError, match="not an event id"):
            calendar.get_event(cal_account, ev_url(caldav, odd), guard=loopback)


def test_get_event_reads_an_occurrence_of_a_series(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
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
    # The server's expanded answer for one occurrence (asked for with expand).
    caldav.query_answer[PERSONAL + "d.ics"] = calendar_object(
        vevent(
            "d", ":20261207T090000Z", ":20261207T093000Z", "Daily", "RECURRENCE-ID:20261207T090000Z"
        )
    )
    base = ev_url(caldav, "d.ics")
    moved = calendar.get_event(cal_account, base + "#20261205T090000Z", guard=loopback)
    assert moved["subject"] == "Daily (moved)" and moved["start"] == "2026-12-05T12:00:00+01:00"
    plain = calendar.get_event(cal_account, base + "#20261207T090000Z", guard=loopback)
    assert plain["start"] == "2026-12-07T10:00:00+01:00"
    assert plain["end"] == "2026-12-07T10:30:00+01:00"
    assert plain["recurring"] is True and plain["id"] == base + "#20261207T090000Z"
    multiget = caldav.requests("REPORT")[-1].body.decode()
    assert "calendar-multiget" in multiget and "<c:expand" in multiget
    # An occurrence the server does not return is not made up.
    with pytest.raises(mailbox.MailError, match="occurrence was not found"):
        calendar.get_event(cal_account, base + "#20261208T090000Z", guard=loopback)
    with pytest.raises(mailbox.MailError, match="occurrence was not found"):
        calendar.get_event(cal_account, base + "#20261207T091500Z", guard=loopback)


def test_an_unreadable_recurrence_id_is_skipped(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "u.ics", calendar_object(vevent("u", ":20261201T090000Z", ":20261201T093000Z"))
    )
    caldav.query_answer[PERSONAL + "u.ics"] = calendar_object(
        vevent("u", ":20261210T090000Z", ":20261210T093000Z", "Bad", "RECURRENCE-ID:garbage"),
        vevent(
            "u", ":20261211T090000Z", ":20261211T093000Z", "Good", "RECURRENCE-ID:20261211T090000Z"
        ),
    )
    result = calendar.list_events(cal_account, start="2026-12-10", end="2026-12-12", guard=loopback)
    assert [e["subject"] for e in result["events"]] == ["Good"]
    assert any("could not be read" in n for n in result["notes"])


def test_free_busy_says_once_when_the_list_was_cut(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    for i in range(250):
        minute = f"{i % 60:02d}"
        hour = f"{8 + i // 60:02d}"
        caldav.add(
            PERSONAL + f"n{i}.ics",
            calendar_object(
                vevent(f"n{i}", f":20261210T{hour}{minute}00Z", f":20261210T{hour}{minute}30Z")
            ),
        )
    window = {"start": "2026-12-10T00:00", "end": "2026-12-11T00:00"}
    full = calendar.check_free_busy(cal_account, guard=loopback, **window)
    assert full["notes"] == []
    caldav.add(
        PERSONAL + "n250.ics",
        calendar_object(vevent("n250", ":20261210T200000Z", ":20261210T201000Z")),
    )
    cut = calendar.check_free_busy(cal_account, guard=loopback, **window)
    assert len(cut["notes"]) == 1 and "250" in cut["notes"][0], cut["notes"]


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
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, event_id: str
) -> None:
    base = caldav.url("").rstrip("/")
    with pytest.raises(mailbox.MailError, match=r"not in one of your calendars|not an event id"):
        calendar.get_event(cal_account, event_id.format(base=base), guard=loopback)
    assert caldav.requests("REPORT") == []


def test_a_missing_event_says_so(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    with pytest.raises(mailbox.MailError, match="not found"):
        calendar.get_event(cal_account, ev_url(caldav, "gone.ics"), guard=loopback)


# --- free/busy ------------------------------------------------------------------------


def test_free_busy_covers_own_calendars_and_others_are_unknown(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "a.ics",
        calendar_object(vevent("a", ":20261210T090000Z", ":20261210T100000Z", "Secret merger")),
    )
    caldav.add(
        SHARED + "b.ics",
        calendar_object(
            vevent("b", ":20261210T093000Z", ":20261210T110000Z", "Team sync", "LOCATION:Room 9")
        ),
    )
    result = calendar.check_free_busy(
        cal_account,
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
    tools: ModuleType, caldav: FakeCalDav, cal_env: None
) -> None:
    caldav.add(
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
    "calendar_create_event": {
        "subject": "X",
        "start": "2026-12-10T08:00",
        "end": "2026-12-10T09:00",
    },
    "calendar_update_event": {
        "eventId": "https://dav.example.test/a.ics",
        "subject": "X",
        "start": "2026-12-10T08:00",
        "end": "2026-12-10T09:00",
        "attendees": [],
        "current_subject": "X",
        "current_start": "2026-12-10T08:00",
        "resources": [],
    },
    "calendar_cancel_event": {
        "eventId": "https://dav.example.test/a.ics",
        "subject": "X",
        "start": "2026-12-10T08:00",
        "attendees": [],
        "resources": [],
    },
    "calendar_respond_to_invite": {
        "eventId": "https://dav.example.test/a.ics",
        "response": "accept",
        "subject": "X",
        "start": "2026-12-10T08:00",
        "organizer": "bob@example.test",
    },
}


def test_every_calendar_tool_is_offered(tools: ModuleType) -> None:
    names = {t.name for t in tools.TOOLS if t.name.startswith("calendar_")}
    assert names == set(CALENDAR_CALLS)
    assert names <= set(tools.CALL_HANDLERS)


@pytest.mark.parametrize("name", sorted(CALENDAR_CALLS))
async def test_without_a_calendar_every_tool_says_how_to_set_one_up(
    tools: ModuleType,
    mailbox: ModuleType,
    caldav: FakeCalDav,
    cal_env: None,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.delenv("MAIL_CALDAV_URL")
    with pytest.raises(mailbox.MailError, match="CalDAV URL") as caught:
        await tools.CALL_HANDLERS[name](dict(CALENDAR_CALLS[name]))
    assert "login" in str(caught.value)
    assert caldav.server.requests == []


# --- a real server --------------------------------------------------------------------


def stalwart_account(mailbox: ModuleType, stalwart: Stalwart, **overrides: str) -> Any:
    return mailbox.Account.from_fields(
        stalwart.fields(AGENT, caldav_url=stalwart.base, time_zone="Europe/Berlin", **overrides)
    )


def stalwart_put(dav: ModuleType, cal_account: Any, data: bytes) -> str:
    web = dav.client_for(cal_account, "calendar", None)
    home = dav.discover(web, cal_account.caldav_url, "calendar")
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
