"""Time handling and free/busy for the calendar tools: what a time the agent
writes means, how a half-given range is filled, how busy blocks merge, where
the free gaps are, and that free/busy never shows what an event is about."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest

BERLIN = ZoneInfo("Europe/Berlin")


def at(text: str, zone: ZoneInfo = BERLIN) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=zone)


# --- parse_time -------------------------------------------------------------------


def test_a_time_with_an_offset_is_taken_as_given(calendar: ModuleType) -> None:
    value = calendar.parse_time("2026-12-10T14:00:00+05:30", BERLIN)
    assert value == datetime(2026, 12, 10, 8, 30, tzinfo=UTC)
    assert value.utcoffset() == timedelta(hours=5, minutes=30)
    assert calendar.parse_time("2026-12-10T14:00Z", BERLIN) == datetime(
        2026, 12, 10, 14, tzinfo=UTC
    )


def test_a_naive_time_is_read_in_the_zone_across_a_dst_switch(calendar: ModuleType) -> None:
    # 29 March 2026: Berlin switches from +01:00 to +02:00 at 02:00.
    before = calendar.parse_time("2026-03-29T01:30", BERLIN)
    after = calendar.parse_time("2026-03-29T10:00", BERLIN)
    assert before.utcoffset() == timedelta(hours=1)
    assert after.utcoffset() == timedelta(hours=2)
    assert after.astimezone(UTC) == datetime(2026, 3, 29, 8, tzinfo=UTC)
    # The autumn switch: 25 October 2026, 03:00 back to 02:00.
    autumn = calendar.parse_time("2026-10-25T12:00", BERLIN)
    assert autumn.astimezone(UTC) == datetime(2026, 10, 25, 11, tzinfo=UTC)


def test_a_date_alone_is_all_day(calendar: ModuleType) -> None:
    assert calendar.parse_time("2026-12-10", BERLIN) == date(2026, 12, 10)


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        "tomorrow",
        "2026-13-01",
        "2026-12-10T25:00",
        "10.12.2026",
        "2026-12-10T10:00\x00",
        "x" * 80,
    ],
)
def test_garbage_is_refused_with_the_expected_form(
    calendar: ModuleType, mailbox: ModuleType, garbage: str
) -> None:
    with pytest.raises(mailbox.MailError, match="ISO 8601"):
        calendar.parse_time(garbage, BERLIN)


def test_a_non_text_time_is_refused(calendar: ModuleType, mailbox: ModuleType) -> None:
    with pytest.raises(mailbox.MailError, match="ISO 8601"):
        calendar.parse_time(12, BERLIN)


# --- the range of a listing ---------------------------------------------------------

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def test_a_full_range_is_kept(calendar: ModuleType) -> None:
    start, end = calendar.time_range("2026-12-10T08:00", "2026-12-10T18:00", BERLIN, now=NOW)
    assert (start, end) == (at("2026-12-10T08:00"), at("2026-12-10T18:00"))


def test_dates_cover_whole_days_in_the_zone(calendar: ModuleType) -> None:
    start, end = calendar.time_range("2026-12-10", "2026-12-10", BERLIN, now=NOW)
    assert (start, end) == (at("2026-12-10T00:00"), at("2026-12-11T00:00"))


def test_only_a_start_reads_the_week_after_it(calendar: ModuleType) -> None:
    start, end = calendar.time_range("2026-12-10T08:00", "", BERLIN, now=NOW)
    assert end - start == timedelta(days=7)


def test_only_an_end_reads_from_now_or_the_week_before(calendar: ModuleType) -> None:
    start, end = calendar.time_range("", "2026-12-09T00:00", BERLIN, now=NOW)
    assert (start, end) == (NOW, at("2026-12-09T00:00"))
    start, end = calendar.time_range("", "2026-12-01T00:00", BERLIN, now=NOW)
    assert (start, end) == (at("2026-11-24T00:00"), at("2026-12-01T00:00"))


def test_no_range_reads_the_coming_week(calendar: ModuleType) -> None:
    assert calendar.time_range("", "", BERLIN, now=NOW) == (NOW, NOW + timedelta(days=7))


def test_an_empty_or_huge_range_is_refused(calendar: ModuleType, mailbox: ModuleType) -> None:
    with pytest.raises(mailbox.MailError, match="after"):
        calendar.time_range("2026-12-10T10:00", "2026-12-10T09:00", BERLIN, now=NOW)
    with pytest.raises(mailbox.MailError, match="366 days"):
        calendar.time_range("2026-01-01", "2027-06-01", BERLIN, now=NOW)


# --- the neutral event --------------------------------------------------------------


def event(calendar: ModuleType, start: Any, end: Any, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "id": "https://dav.example.test/cal/alice/personal/1.ics",
        "calendar_id": "https://dav.example.test/cal/alice/personal/",
        "subject": "Secret board meeting",
        "start": start,
        "end": end,
        "all_day": isinstance(start, date) and not isinstance(start, datetime),
        "location": "Room 7",
        "body": "Agenda: layoffs",
        "organizer": "boss@example.test",
        "attendees": (),
        "my_status": None,
        "status": "confirmed",
        "recurring": False,
    }
    values.update(overrides)
    return calendar.Event(**values)


def test_an_event_shows_its_times_in_the_login_zone(calendar: ModuleType) -> None:
    found = event(
        calendar,
        datetime(2026, 12, 10, 9, tzinfo=UTC),
        datetime(2026, 12, 10, 10, tzinfo=UTC),
        attendees=(calendar.Attendee("bob@example.test", "Bob", "accepted"),),
    ).as_result(BERLIN)
    assert found["start"] == "2026-12-10T10:00:00+01:00"
    assert found["end"] == "2026-12-10T11:00:00+01:00"
    assert found["time_zone"] == "Europe/Berlin"
    assert found["attendees"] == [
        {"email": "bob@example.test", "name": "Bob", "status": "accepted"}
    ]
    assert found["all_day"] is False


def test_an_all_day_event_shows_dates_and_a_long_body_is_cut(calendar: ModuleType) -> None:
    found = event(calendar, date(2026, 12, 10), date(2026, 12, 11), body="x" * 5000).as_result(
        BERLIN
    )
    assert (found["start"], found["end"], found["all_day"]) == ("2026-12-10", "2026-12-11", True)
    assert len(found["body"]) == 4000 and found["body_truncated"] is True


# --- free/busy ----------------------------------------------------------------------

DAY = (at("2026-12-10T08:00"), at("2026-12-10T18:00"))


def test_busy_blocks_merge_and_free_events_are_dropped(calendar: ModuleType) -> None:
    events = [
        event(calendar, at("2026-12-10T09:00"), at("2026-12-10T10:00")),
        event(calendar, at("2026-12-10T09:30"), at("2026-12-10T11:00")),
        event(calendar, at("2026-12-10T11:00"), at("2026-12-10T11:30")),  # touches: merged
        event(calendar, at("2026-12-10T13:00"), at("2026-12-10T14:00"), transparent=True),
        event(calendar, at("2026-12-10T14:00"), at("2026-12-10T15:00"), status="cancelled"),
        event(calendar, at("2026-12-10T15:00"), at("2026-12-10T16:00"), my_status="declined"),
        event(calendar, at("2026-12-10T17:00"), at("2026-12-10T19:00")),  # clipped
    ]
    result = calendar.free_busy(events, *DAY, None)
    assert result["busy"] == [
        {"start": "2026-12-10T09:00:00+01:00", "end": "2026-12-10T11:30:00+01:00"},
        {"start": "2026-12-10T17:00:00+01:00", "end": "2026-12-10T18:00:00+01:00"},
    ]
    assert "free" not in result


def test_an_all_day_event_blocks_the_whole_day(calendar: ModuleType) -> None:
    result = calendar.free_busy([event(calendar, date(2026, 12, 10), date(2026, 12, 11))], *DAY, 30)
    assert result["busy"] == [
        {"start": "2026-12-10T08:00:00+01:00", "end": "2026-12-10T18:00:00+01:00"}
    ]
    assert result["free"] == []


def test_free_gaps_respect_the_duration(calendar: ModuleType) -> None:
    events = [
        event(calendar, at("2026-12-10T08:30"), at("2026-12-10T10:00")),
        event(calendar, at("2026-12-10T10:45"), at("2026-12-10T12:00")),
        event(calendar, at("2026-12-10T13:00"), at("2026-12-10T17:30")),
    ]
    result = calendar.free_busy(events, *DAY, 45)
    assert result["free"] == [
        {"start": "2026-12-10T10:00:00+01:00", "end": "2026-12-10T10:45:00+01:00"},
        {"start": "2026-12-10T12:00:00+01:00", "end": "2026-12-10T13:00:00+01:00"},
    ]
    shorter = calendar.free_busy(events, *DAY, 30)["free"]
    assert {"start": "2026-12-10T08:00:00+01:00", "end": "2026-12-10T08:30:00+01:00"} in shorter
    assert {"start": "2026-12-10T17:30:00+01:00", "end": "2026-12-10T18:00:00+01:00"} in shorter


def test_free_busy_never_shows_what_an_event_is(calendar: ModuleType) -> None:
    events = [
        event(
            calendar,
            at("2026-12-10T09:00"),
            at("2026-12-10T10:00"),
            attendees=(calendar.Attendee("ceo@example.test", "CEO", "accepted"),),
        )
    ]
    text = json.dumps(calendar.free_busy(events, *DAY, 30))
    for secret in ("Secret", "Room 7", "layoffs", "ceo@", "boss@", "personal/1.ics"):
        assert secret not in text


def test_free_busy_accepts_any_offset_and_answers_in_it(calendar: ModuleType) -> None:
    plus_one = timezone(timedelta(hours=1))
    start = datetime(2026, 12, 10, 8, tzinfo=plus_one)
    result = calendar.free_busy([], start, start + timedelta(hours=1), 60)
    assert result["free"] == [
        {"start": "2026-12-10T08:00:00+01:00", "end": "2026-12-10T09:00:00+01:00"}
    ]
