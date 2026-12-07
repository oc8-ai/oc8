"""The calendar tools over CalDAV, writing: creating with our own UID,
text that cannot add properties, the attendee cap, invitations only when the
server schedules, edits that keep everything they do not change, binding to
what was approved (title, start, attendees, organizer) with a conditional
write, never a DELETE, and recurring events left alone.

The server is `FakeCalDav` (caldav_fake.py); the last test runs against a
real Stalwart (`stalwart_server`, skipped without Docker)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

import pytest

from .caldav_fake import (
    ADDRESS,
    PERSONAL,
    SHARED,
    FakeCalDav,
    calendar_object,
    login,
    loopback,
    vevent,
)
from .conftest import AGENT, ALICE, Stalwart
from .test_email_calendar_caldav import stalwart_account, stalwart_put


def puts(caldav: FakeCalDav) -> list[Any]:
    return caldav.requests("PUT")


def unfolded(data: bytes) -> str:
    return re.sub(r"\r\n[ \t]", "", data.decode())


def lines(data: bytes) -> list[str]:
    return unfolded(data).split("\r\n")


def stored(caldav: FakeCalDav, name: str, collection: str = PERSONAL) -> list[str]:
    return lines(caldav.objects[collection + name][1])


def meeting(*extra: str, start: str = ":20261210T090000Z", summary: str = "Kickoff") -> bytes:
    return calendar_object(
        vevent(
            "m-1",
            start,
            ":20261210T100000Z",
            summary,
            f'ORGANIZER;CN="Alice":mailto:{ADDRESS}',
            f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ADDRESS}",
            "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;RSVP=TRUE:mailto:bob@example.test",
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:carol@example.test",
            "SEQUENCE:2",
            *extra,
        )
    )


def invite(*extra: str) -> bytes:
    return calendar_object(
        vevent(
            "i-1",
            ":20261211T130000Z",
            ":20261211T140000Z",
            "Budget review",
            "ORGANIZER:mailto:bob@example.test",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:bob@example.test",
            f"ATTENDEE;CN=Alice;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{ADDRESS}",
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:carol@example.test",
            *extra,
        )
    )


# --- create ---------------------------------------------------------------------------


def test_create_uses_our_own_uid_and_if_none_match(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    result = calendar.create_event(
        cal_account,
        subject="Kickoff",
        start="2026-12-10T10:00",
        end="2026-12-10T11:00",
        attendees=["Bob@Example.test", ADDRESS],
        location="Room 1",
        body="Agenda",
        guard=loopback,
    )
    [put] = puts(caldav)
    assert put.headers["if-none-match"] == "*" and "if-match" not in put.headers
    assert put.path.startswith(PERSONAL) and put.path.endswith(".ics")
    body = lines(put.body)
    uid = next(line for line in body if line.startswith("UID:"))
    assert re.fullmatch(r"UID:[0-9a-f-]{36}@example\.test", uid)
    assert "DTSTART:20261210T090000Z" in body and "DTEND:20261210T100000Z" in body
    assert "SUMMARY:Kickoff" in body and "LOCATION:Room 1" in body
    assert "SEQUENCE:0" in body and "STATUS:CONFIRMED" in body
    assert any(line.startswith("ORGANIZER") and ADDRESS in line for line in body)
    attendees = [line for line in body if line.startswith("ATTENDEE")]
    assert attendees == ["ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:bob@example.test"]
    assert result["invitations_sent"] is True
    assert result["id"] == caldav.url(put.path)
    assert result["event"]["attendees"][0]["email"] == "bob@example.test"
    assert result["event"]["start"] == "2026-12-10T10:00:00+01:00"


def test_create_without_attendees_has_no_organizer_and_dates_are_all_day(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    result = calendar.create_event(
        cal_account, subject="Holiday", start="2026-12-24", end="2026-12-27", guard=loopback
    )
    body = lines(puts(caldav)[0].body)
    assert "DTSTART;VALUE=DATE:20261224" in body and "DTEND;VALUE=DATE:20261227" in body
    assert not any(line.startswith(("ORGANIZER", "ATTENDEE")) for line in body)
    assert result["invitations_sent"] is False and result["event"]["all_day"] is True


def test_a_subject_with_line_breaks_stays_one_property(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    calendar.create_event(
        cal_account,
        subject="Hi\r\nATTENDEE:mailto:evil@example.test\nX-EVIL:1",
        start="2026-12-10T10:00",
        end="2026-12-10T11:00",
        body="a\r\nEND:VEVENT\r\nBEGIN:VEVENT",
        guard=loopback,
    )
    body = lines(puts(caldav)[0].body)
    assert not any(line.startswith(("ATTENDEE", "X-EVIL")) for line in body)
    assert body.count("BEGIN:VEVENT") == 1
    [summary] = [line for line in body if line.startswith("SUMMARY")]
    assert summary == "SUMMARY:Hi\\nATTENDEE:mailto:evil@example.test\\nX-EVIL:1"


def test_fifty_one_attendees_are_refused(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    many = [f"p{i}@example.test" for i in range(51)]
    with pytest.raises(mailbox.MailError, match=r"50 attendees"):
        calendar.create_event(
            cal_account,
            subject="Town hall",
            start="2026-12-10T10:00",
            end="2026-12-10T11:00",
            attendees=many,
            guard=loopback,
        )
    assert caldav.server.requests == []


@pytest.mark.parametrize(
    "bad", ["not-an-address", "bob@example.test\nX-EVIL:1", 'a"b@example.test']
)
def test_a_bad_attendee_is_refused(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, bad: str
) -> None:
    with pytest.raises(mailbox.MailError, match="not a valid email address"):
        calendar.create_event(
            cal_account,
            subject="X",
            start="2026-12-10T10:00",
            end="2026-12-10T11:00",
            attendees=[bad],
            guard=loopback,
        )
    assert caldav.server.requests == []


def test_without_auto_schedule_invitations_are_not_sent(
    calendar: ModuleType, mailbox: ModuleType, https_server: Any
) -> None:
    caldav = FakeCalDav(https_server, auto_schedule=False)
    account = mailbox.Account.from_fields(login(caldav))
    result = calendar.create_event(
        account,
        subject="Kickoff",
        start="2026-12-10T10:00",
        end="2026-12-10T11:00",
        attendees=["bob@example.test"],
        guard=loopback,
    )
    assert result["invitations_sent"] is False
    assert "tell the attendees yourself" in " ".join(result["notes"])


def test_a_read_only_calendar_is_refused_for_create(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    with pytest.raises(mailbox.MailError, match="read-only"):
        calendar.create_event(
            cal_account,
            subject="X",
            start="2026-12-10T10:00",
            end="2026-12-10T11:00",
            calendar_id=caldav.url(SHARED),
            guard=loopback,
        )
    assert puts(caldav) == []


def test_the_organizer_must_be_a_calendar_address_of_the_account(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.addresses = ["mailto:someone-else@example.test"]
    with pytest.raises(mailbox.MailError, match="calendar address"):
        calendar.create_event(
            cal_account,
            subject="X",
            start="2026-12-10T10:00",
            end="2026-12-10T11:00",
            attendees=["bob@example.test"],
            guard=loopback,
        )
    assert puts(caldav) == []


@pytest.mark.parametrize(
    ("start", "end", "match"),
    [
        ("2026-12-10T11:00", "2026-12-10T10:00", "after"),
        ("2026-12-10", "2026-12-10T10:00", "both"),
        ("soon", "2026-12-10T10:00", "ISO 8601"),
    ],
)
def test_bad_times_are_refused(
    calendar: ModuleType,
    mailbox: ModuleType,
    cal_account: Any,
    caldav: FakeCalDav,
    start: str,
    end: str,
    match: str,
) -> None:
    with pytest.raises(mailbox.MailError, match=match):
        calendar.create_event(cal_account, subject="X", start=start, end=end, guard=loopback)


def test_a_time_zone_of_the_call_reads_naive_times(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    calendar.create_event(
        cal_account,
        subject="Call",
        start="2026-12-10T10:00",
        end="2026-12-10T11:00",
        time_zone="America/New_York",
        guard=loopback,
    )
    assert "DTSTART:20261210T150000Z" in lines(puts(caldav)[0].body)


# --- update ---------------------------------------------------------------------------


def update(calendar: ModuleType, cal_account: Any, caldav: FakeCalDav, **overrides: Any) -> Any:
    args: dict[str, Any] = {
        "event_id": caldav.url(PERSONAL + "m.ics"),
        "subject": "Kickoff (moved)",
        "start": "2026-12-10T14:00",
        "end": "2026-12-10T15:00",
        "attendees": ["bob@example.test", "dora@example.test"],
        "guard": loopback,
    }
    args.update(overrides)
    return calendar.update_event(cal_account, **args)


def test_update_edits_in_place_and_keeps_what_it_does_not_change(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    etag = caldav.add(
        PERSONAL + "m.ics",
        meeting(
            "X-VENDOR-THING;X-PARAM=1:keep me",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "TRIGGER:-PT15M",
            "DESCRIPTION:Reminder",
            "END:VALARM",
        ),
    )
    result = update(calendar, cal_account, caldav, comment="New room")
    [put] = puts(caldav)
    assert put.headers["if-match"] == etag and "if-none-match" not in put.headers
    body = stored(caldav, "m.ics")
    assert "X-VENDOR-THING;X-PARAM=1:keep me" in body
    assert body[body.index("BEGIN:VALARM") : body.index("END:VALARM") + 1] == [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:-PT15M",
        "DESCRIPTION:Reminder",
        "END:VALARM",
    ]
    assert "SUMMARY:Kickoff (moved)" in body
    assert "DTSTART:20261210T130000Z" in body and "DTEND:20261210T140000Z" in body
    assert "SEQUENCE:3" in body and "UID:m-1" in body
    attendees = [line for line in body if line.startswith("ATTENDEE")]
    assert attendees == [
        f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ADDRESS}",
        "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;RSVP=TRUE:mailto:bob@example.test",
        "ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:dora@example.test",
    ]
    assert "COMMENT:New room" in body
    assert result["event"]["subject"] == "Kickoff (moved)"
    assert {a["email"] for a in result["event"]["attendees"]} == {
        ADDRESS,
        "bob@example.test",
        "dora@example.test",
    }


def test_an_update_keeps_location_and_body_unless_given(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting("LOCATION:Room 1", "DESCRIPTION:Old text"))
    update(calendar, cal_account, caldav)
    body = stored(caldav, "m.ics")
    assert "LOCATION:Room 1" in body and "DESCRIPTION:Old text" in body
    update(calendar, cal_account, caldav, location="", body="New text")
    body = stored(caldav, "m.ics")
    assert not any(line.startswith("LOCATION") for line in body)
    assert "DESCRIPTION:New text" in body


def test_without_an_etag_the_event_is_read_again(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    caldav.send_etag = False
    before = len(caldav.requests("REPORT"))
    result = update(calendar, cal_account, caldav)
    # One read to bind, one to write, one after the write.
    assert len(caldav.requests("REPORT")) - before == 3
    assert result["event"]["subject"] == "Kickoff (moved)"


def test_a_change_meanwhile_is_a_conflict_and_nothing_is_overwritten(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    caldav.stale_etag = '"stale"'
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        update(calendar, cal_account, caldav)
    assert "SUMMARY:Kickoff" in stored(caldav, "m.ics")


def test_update_refuses_a_recurring_event_and_an_occurrence(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting("RRULE:FREQ=WEEKLY"))
    for event_id in (
        caldav.url(PERSONAL + "m.ics"),
        caldav.url(PERSONAL + "m.ics#20261217T090000Z"),
    ):
        with pytest.raises(mailbox.MailError, match=r"recurring.*calendar app"):
            update(calendar, cal_account, caldav, event_id=event_id)
    assert puts(caldav) == []


def test_only_the_organizer_may_change_an_event(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite())
    with pytest.raises(mailbox.MailError, match="calendar_respond_to_invite"):
        update(calendar, cal_account, caldav, event_id=caldav.url(PERSONAL + "i.ics"))
    assert puts(caldav) == []


def test_a_read_only_calendar_is_refused_for_update(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(SHARED + "m.ics", meeting())
    with pytest.raises(mailbox.MailError, match="read-only"):
        update(calendar, cal_account, caldav, event_id=caldav.url(SHARED + "m.ics"))
    assert puts(caldav) == []


# --- cancel ---------------------------------------------------------------------------


def cancel(calendar: ModuleType, cal_account: Any, caldav: FakeCalDav, **overrides: Any) -> Any:
    args: dict[str, Any] = {
        "event_id": caldav.url(PERSONAL + "m.ics"),
        "subject": "  kickoff ",
        "start": "2026-12-10T10:00",
        "attendees": ["bob@example.test", "CAROL@example.test"],
        "guard": loopback,
    }
    args.update(overrides)
    return calendar.cancel_event(cal_account, **args)


def test_cancel_sets_the_status_and_never_deletes(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    etag = caldav.add(PERSONAL + "m.ics", meeting())
    result = cancel(calendar, cal_account, caldav, comment="Sorry, ill")
    [put] = puts(caldav)
    assert put.headers["if-match"] == etag
    body = stored(caldav, "m.ics")
    assert "STATUS:CANCELLED" in body and "SEQUENCE:3" in body
    assert "COMMENT:Sorry\\, ill" in body
    assert "SUMMARY:Kickoff" in body
    assert result["event"]["status"] == "cancelled" and result["invitations_sent"] is True
    assert {r.method for r in caldav.server.requests} <= {"PROPFIND", "OPTIONS", "REPORT", "PUT"}


def test_cancel_with_the_wrong_start_is_refused_and_names_the_current_one(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    with pytest.raises(mailbox.MailError) as caught:
        cancel(calendar, cal_account, caldav, start="2026-12-10T11:00")
    text = str(caught.value)
    assert "start" in text and "2026-12-10T10:00:00+01:00" in text and "approval" in text
    assert puts(caldav) == []


def test_cancel_with_an_attendee_missing_is_refused(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    with pytest.raises(mailbox.MailError, match=r"carol@example\.test"):
        cancel(calendar, cal_account, caldav, attendees=["bob@example.test"])
    with pytest.raises(mailbox.MailError, match="attendees"):
        cancel(calendar, cal_account, caldav, subject="Other title")
    assert puts(caldav) == []


def test_cancel_refuses_a_recurring_event(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting("RRULE:FREQ=DAILY"))
    with pytest.raises(mailbox.MailError, match="recurring"):
        cancel(calendar, cal_account, caldav)
    assert puts(caldav) == []


def test_cancel_conflict_is_reported(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    caldav.stale_etag = '"stale"'
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        cancel(calendar, cal_account, caldav)
    assert "STATUS:CANCELLED" not in stored(caldav, "m.ics")


# --- respond --------------------------------------------------------------------------


def respond(calendar: ModuleType, cal_account: Any, caldav: FakeCalDav, **overrides: Any) -> Any:
    args: dict[str, Any] = {
        "event_id": caldav.url(PERSONAL + "i.ics"),
        "response": "accept",
        "subject": "Budget review",
        "start": "2026-12-11T14:00",
        "organizer": "Bob@example.test",
        "guard": loopback,
    }
    args.update(overrides)
    return calendar.respond_to_invite(cal_account, **args)


def test_respond_sets_only_our_partstat(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite())
    before = stored(caldav, "i.ics")
    result = respond(calendar, cal_account, caldav, response="tentative", comment="Maybe late")
    after = stored(caldav, "i.ics")
    changed = [line for line in after if line not in before]
    assert sorted(changed) == sorted(
        [
            f'ATTENDEE;CN="Alice";PARTSTAT=TENTATIVE;RSVP=TRUE:mailto:{ADDRESS}',
            next(line for line in after if line.startswith("DTSTAMP")),
            "COMMENT:Maybe late",
        ]
    )
    assert "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:carol@example.test" in after
    assert result["event"]["my_status"] == "tentative"


def test_respond_checks_the_organizer(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite())
    with pytest.raises(mailbox.MailError, match="organizer"):
        respond(calendar, cal_account, caldav, organizer="mallory@example.test")
    assert puts(caldav) == []


def test_respond_when_not_invited_is_refused(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "o.ics",
        calendar_object(
            vevent(
                "o-1",
                ":20261211T130000Z",
                ":20261211T140000Z",
                "Budget review",
                "ORGANIZER:mailto:bob@example.test",
                "ATTENDEE:mailto:carol@example.test",
            )
        ),
    )
    with pytest.raises(mailbox.MailError, match="not invited"):
        respond(calendar, cal_account, caldav, event_id=caldav.url(PERSONAL + "o.ics"))


def test_respond_on_an_occurrence_answers_the_series(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite("RRULE:FREQ=WEEKLY"))
    result = respond(
        calendar,
        cal_account,
        caldav,
        event_id=caldav.url(PERSONAL + "i.ics#20261218T130000Z"),
        start="2026-12-18T14:00",
        response="decline",
    )
    assert f'ATTENDEE;CN="Alice";PARTSTAT=DECLINED;RSVP=TRUE:mailto:{ADDRESS}' in stored(
        caldav, "i.ics"
    )
    assert any("whole series" in n for n in result["notes"])


# --- the tools ------------------------------------------------------------------------


async def test_the_tools_write_the_calendar(
    tools: ModuleType, caldav: FakeCalDav, cal_env: None
) -> None:
    handlers = tools.CALL_HANDLERS
    created = await handlers["calendar_create_event"](
        {
            "subject": "Tool meeting",
            "start": "2026-12-10T10:00",
            "end": "2026-12-10T11:00",
            "attendees": ["bob@example.test"],
            "calendarId": caldav.url(PERSONAL),
        }
    )
    event_id = created["id"]
    updated = await handlers["calendar_update_event"](
        {
            "eventId": event_id,
            "subject": "Tool meeting",
            "start": "2026-12-10T12:00",
            "end": "2026-12-10T13:00",
            "attendees": ["bob@example.test"],
        }
    )
    assert updated["event"]["start"] == "2026-12-10T12:00:00+01:00"
    cancelled = await handlers["calendar_cancel_event"](
        {
            "eventId": event_id,
            "subject": "Tool meeting",
            "start": "2026-12-10T12:00",
            "attendees": ["bob@example.test"],
        }
    )
    assert cancelled["event"]["status"] == "cancelled"


async def test_update_needs_the_full_state(
    tools: ModuleType, mailbox: ModuleType, caldav: FakeCalDav, cal_env: None
) -> None:
    with pytest.raises(mailbox.MailError, match="`attendees` is required"):
        await tools.CALL_HANDLERS["calendar_update_event"](
            {
                "eventId": caldav.url(PERSONAL + "m.ics"),
                "subject": "X",
                "start": "2026-12-10T12:00",
                "end": "2026-12-10T13:00",
            }
        )


# --- a real server --------------------------------------------------------------------


def test_stalwart_creates_changes_and_cancels(
    stalwart: Stalwart, calendar: ModuleType, mailbox: ModuleType, dav: ModuleType
) -> None:
    account = stalwart_account(mailbox, stalwart)
    day = datetime(2027, 3, 3, 9, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 300)
    start = day.isoformat()
    end = (day + timedelta(hours=1)).isoformat()
    created = calendar.create_event(
        account, subject="Live meeting", start=start, end=end, attendees=[ALICE["address"]]
    )
    event_id = created["id"]
    assert created["invitations_sent"] is True
    got = calendar.get_event(account, event_id)
    assert got["subject"] == "Live meeting"
    assert ALICE["address"] in {a["email"] for a in got["attendees"]}
    assert got["organizer"] == AGENT["address"]

    later = (day + timedelta(hours=2)).isoformat()
    updated = calendar.update_event(
        account,
        event_id=event_id,
        subject="Live meeting, moved",
        start=later,
        end=(day + timedelta(hours=3)).isoformat(),
        attendees=[ALICE["address"]],
    )
    assert updated["event"]["subject"] == "Live meeting, moved"

    # The old start no longer matches what the server holds.
    with pytest.raises(mailbox.MailError, match="approval"):
        calendar.cancel_event(
            account,
            event_id=event_id,
            subject="Live meeting, moved",
            start=start,
            attendees=[ALICE["address"]],
        )
    cancelled = calendar.cancel_event(
        account,
        event_id=event_id,
        subject="Live meeting, moved",
        start=later,
        attendees=[ALICE["address"]],
    )
    assert cancelled["event"]["status"] == "cancelled"
    assert calendar.get_event(account, event_id)["status"] == "cancelled"

    # A stale version is a conflict on a real server too.
    backend = calendar.backend_for(account, None)
    _, stale = backend.event(event_id)
    calendar.update_event(
        account,
        event_id=event_id,
        subject="Live meeting, moved again",
        start=later,
        end=(day + timedelta(hours=3)).isoformat(),
        attendees=[ALICE["address"]],
    )
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        calendar.backend_for(account, None).cancel(event_id, stale, "")

    # A recurring series is left to the calendar app.
    stamp = day.strftime("%Y%m%dT%H%M%SZ")
    until = (day + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    series = stalwart_put(
        dav,
        account,
        calendar_object(
            vevent(uuid.uuid4().hex, f":{stamp}", f":{until}", "Live series", "RRULE:FREQ=DAILY")
        ),
    )
    with pytest.raises(mailbox.MailError, match="recurring"):
        calendar.cancel_event(
            account, event_id=series, subject="Live series", start=start, attendees=[]
        )
    with pytest.raises(mailbox.MailError, match="recurring"):
        calendar.update_event(
            account,
            event_id=series,
            subject="Live series",
            start=start,
            end=end,
            attendees=[],
        )
