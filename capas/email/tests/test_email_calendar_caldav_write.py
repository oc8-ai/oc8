"""The calendar tools over CalDAV, writing: creating with our own UID,
text that cannot add properties, the attendee cap, invitations only when the
server schedules, edits that keep everything they do not change, binding to
what was approved (title, start, attendees, organizer) with a conditional
write, never a DELETE, and recurring events left alone.

The server is `FakeCalDav` (caldav_fake.py); the last test runs against a
real Stalwart (`stalwart_server`, skipped without Docker)."""

from __future__ import annotations

import json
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
        "remove_attendees": ["carol@example.test"],
        "current_subject": "Kickoff",
        "current_start": "2026-12-10T10:00",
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
        # The time moved: Bob is asked again; our own answer stays.
        'ATTENDEE;CN="Bob";PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:bob@example.test',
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
    update(
        calendar,
        cal_account,
        caldav,
        location="",
        body="New text",
        remove_attendees=[],
        current_subject="Kickoff (moved)",
        current_start="2026-12-10T14:00",
    )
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
    with pytest.raises(mailbox.MailError, match=r"\(subject differ"):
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


def test_respond_refuses_an_occurrence_and_names_the_series(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite("RRULE:FREQ=WEEKLY"))
    series = caldav.url(PERSONAL + "i.ics")
    with pytest.raises(mailbox.MailError, match="series") as caught:
        respond(calendar, cal_account, caldav, event_id=series + "#20261218T130000Z")
    assert series + "`" in str(caught.value) or series in str(caught.value)
    assert puts(caldav) == []


def test_respond_on_a_series_answers_all_of_it(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "i.ics", invite("RRULE:FREQ=WEEKLY"))
    result = respond(calendar, cal_account, caldav, response="decline")
    assert f'ATTENDEE;CN="Alice";PARTSTAT=DECLINED;RSVP=TRUE:mailto:{ADDRESS}' in stored(
        caldav, "i.ics"
    )
    assert any("whole series" in n for n in result["notes"])


# --- fix round: binding an update, ids, resources, own addresses -----------------------


def test_an_update_may_not_drop_attendees_the_approval_did_not_name(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    with pytest.raises(mailbox.MailError, match="remove_attendees") as caught:
        update(calendar, cal_account, caldav, remove_attendees=[])
    assert "bob@example.test, carol@example.test" in str(caught.value)
    with pytest.raises(mailbox.MailError, match="remove_attendees"):
        update(
            calendar,
            cal_account,
            caldav,
            remove_attendees=["carol@example.test", "bob@example.test"],
        )
    assert puts(caldav) == []
    update(calendar, cal_account, caldav, remove_attendees=["Carol@Example.test"])
    assert len(puts(caldav)) == 1


def test_an_update_checks_the_current_subject_and_start(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    with pytest.raises(mailbox.MailError, match=r"\(start differ.*2026-12-10T10:00:00\+01:00"):
        update(calendar, cal_account, caldav, current_start="2026-12-10T09:00")
    with pytest.raises(mailbox.MailError, match=r"\(subject differ"):
        update(calendar, cal_account, caldav, current_subject="Retro")
    assert puts(caldav) == []


def test_removing_everyone_still_reaches_them(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    result = update(
        calendar,
        cal_account,
        caldav,
        attendees=[],
        remove_attendees=["bob@example.test", "carol@example.test"],
    )
    assert result["invitations_sent"] is True
    attendees = [line for line in stored(caldav, "m.ics") if line.startswith("ATTENDEE")]
    assert attendees == [f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ADDRESS}"]


def test_an_update_without_a_new_time_keeps_the_answers(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting("COMMENT:Old note"))
    update(
        calendar,
        cal_account,
        caldav,
        start="2026-12-10T10:00",
        end="2026-12-10T11:00",
    )
    body = stored(caldav, "m.ics")
    assert "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;RSVP=TRUE:mailto:bob@example.test" in body
    # No comment in the call: the old one does not travel with the update.
    assert not any(line.startswith("COMMENT") for line in body)


ROOM = "ATTENDEE;CUTYPE=ROOM;CN=Room 7;PARTSTAT=ACCEPTED:urn:uuid:5a1c-room-7"


def test_rooms_survive_an_update_and_are_shown_with_their_name(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting(ROOM))
    got = calendar.get_event(cal_account, caldav.url(PERSONAL + "m.ics"), guard=loopback)
    assert got["resources"] == [ROOM_7]
    assert "urn:uuid:5a1c-room-7" not in {a["email"] for a in got["attendees"]}
    update(calendar, cal_account, caldav, resources=[ROOM_7])
    assert ROOM in stored(caldav, "m.ics")


#: How calendar_get_event shows `ROOM`: its name, then its address.
ROOM_7 = "Room 7 <urn:uuid:5a1c-room-7>"


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_write_must_name_the_rooms_it_reaches(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, write: str
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting(ROOM))
    call = update if write == "update" else cancel
    # Without them, the approval would not show the room that takes the change.
    with pytest.raises(mailbox.MailError, match=r"resources differ") as caught:
        call(calendar, cal_account, caldav)
    assert f'resources ["{ROOM_7}"]' in str(caught.value)
    # Spacing aside, the name must be as shown: the card shows it exactly.
    with pytest.raises(mailbox.MailError, match=r"resources differ"):
        call(calendar, cal_account, caldav, resources=["Room 7 <URN:uuid:5a1c-room-7>"])
    assert puts(caldav) == []
    result = call(calendar, cal_account, caldav, resources=["  Room 7   <urn:uuid:5a1c-room-7> "])
    assert result["event"]["resources"] == [ROOM_7]
    assert len(puts(caldav)) == 1


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_caldav_room_is_bound_by_its_name_and_its_address(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, write: str
) -> None:
    # The card shows what the call gives: a name the server does not have
    # must not pass for the room at that address.
    renamed = ROOM.replace("CN=Room 7", "CN=CEO office")
    caldav.add(PERSONAL + "m.ics", meeting(renamed))
    call = update if write == "update" else cancel
    for given in (ROOM_7, "urn:uuid:5a1c-room-7", "Small room <urn:uuid:5a1c-room-7>"):
        with pytest.raises(mailbox.MailError, match="resources differ") as caught:
            call(calendar, cal_account, caldav, resources=[given])
    assert 'resources ["CEO office <urn:uuid:5a1c-room-7>"]' in str(caught.value)
    assert puts(caldav) == []
    call(calendar, cal_account, caldav, resources=["CEO office <urn:uuid:5a1c-room-7>"])
    assert len(puts(caldav)) == 1


ROOM_8 = "ATTENDEE;CUTYPE=ROOM;CN=Room 8:urn:uuid:5a1c-room-8"


@pytest.mark.parametrize("write", ["update", "cancel"])
@pytest.mark.parametrize(
    "now",
    [
        pytest.param((ROOM, ROOM_8), id="added"),
        pytest.param((), id="removed"),
        pytest.param((ROOM_8,), id="swapped"),
        pytest.param((ROOM, ROOM), id="repeated"),
    ],
)
def test_a_changed_room_set_refuses_the_write(
    calendar: ModuleType,
    mailbox: ModuleType,
    cal_account: Any,
    caldav: FakeCalDav,
    write: str,
    now: tuple[str, ...],
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting(*now))
    call = update if write == "update" else cancel
    with pytest.raises(mailbox.MailError, match="resources differ"):
        call(calendar, cal_account, caldav, resources=[ROOM_7])
    assert puts(caldav) == []


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_room_that_cannot_be_shown_refuses_the_write(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, write: str
) -> None:
    rooms = [f"ATTENDEE;CUTYPE=ROOM:urn:uuid:room-{i}" for i in range(201)]
    caldav.add(PERSONAL + "m.ics", meeting(*rooms))
    call = update if write == "update" else cancel
    with pytest.raises(mailbox.MailError, match="cannot be shown"):
        call(calendar, cal_account, caldav, resources=[f"urn:uuid:room-{i}" for i in range(200)])
    assert puts(caldav) == []


def test_cancel_refuses_hidden_attendees(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    many = [f"ATTENDEE:mailto:p{i}@example.test" for i in range(201)]
    caldav.add(PERSONAL + "big.ics", meeting(*many))
    with pytest.raises(mailbox.MailError, match="200"):
        cancel(
            calendar,
            cal_account,
            caldav,
            event_id=caldav.url(PERSONAL + "big.ics"),
            attendees=[f"p{i}@example.test" for i in range(201)],
        )
    assert puts(caldav) == []


#: A right-to-left override, a tag character and a zero-width space.
HIDDEN_CHARS = ["\u202e", "\U000e0041", "\u200b"]


@pytest.mark.parametrize("char", HIDDEN_CHARS)
def test_an_attendee_address_with_a_hidden_character_is_not_shown_and_blocks_writes(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, char: str
) -> None:
    caldav.add(
        PERSONAL + "m.ics",
        meeting(f"ATTENDEE;CN=Dave;PARTSTAT=ACCEPTED:mailto:dave@exa{char}mple.test"),
    )
    got = calendar.get_event(cal_account, caldav.url(PERSONAL + "m.ics"), guard=loopback)
    assert "dave@" not in json.dumps(got, ensure_ascii=False)
    assert got["more_attendees"] == 1 and got["resources"] == []
    with pytest.raises(mailbox.MailError, match="cannot be shown"):
        cancel(calendar, cal_account, caldav)
    with pytest.raises(mailbox.MailError, match="cannot be shown"):
        update(calendar, cal_account, caldav)
    assert puts(caldav) == []


@pytest.mark.parametrize("char", HIDDEN_CHARS)
def test_an_organizer_address_with_a_hidden_character_blocks_every_write(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, char: str
) -> None:
    caldav.add(
        PERSONAL + "i.ics",
        calendar_object(
            vevent(
                "i-1",
                ":20261211T130000Z",
                ":20261211T140000Z",
                "Budget review",
                f"ORGANIZER:mailto:bob@exa{char}mple.test",
                f"ATTENDEE;CN=Alice;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{ADDRESS}",
            )
        ),
    )
    got = calendar.get_event(cal_account, caldav.url(PERSONAL + "i.ics"), guard=loopback)
    assert char not in json.dumps(got, ensure_ascii=False)
    assert got["organizer"] == ""
    with pytest.raises(mailbox.MailError, match="organizer"):
        respond(calendar, cal_account, caldav, organizer="")
    with pytest.raises(mailbox.MailError, match="organizer"):
        respond(calendar, cal_account, caldav, organizer="bob@example.test")
    caldav.add(
        PERSONAL + "m.ics",
        meeting().replace(
            f'ORGANIZER;CN="Alice":mailto:{ADDRESS}'.encode(),
            f"ORGANIZER:mailto:ali{char}ce@example.test".encode(),
        ),
    )
    with pytest.raises(mailbox.MailError, match="organizer"):
        cancel(calendar, cal_account, caldav)
    with pytest.raises(mailbox.MailError, match="organizer"):
        update(calendar, cal_account, caldav)
    assert puts(caldav) == []


def test_an_address_that_only_lower_cases_to_ascii_is_hidden_and_blocks_writes(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    # The Kelvin sign lower-cases to an ASCII "k": checked before lower-casing.
    caldav.add(
        PERSONAL + "m.ics",
        meeting("ATTENDEE;CN=Kate;PARTSTAT=ACCEPTED:mailto:\u212aate@example.test"),
    )
    got = calendar.get_event(cal_account, caldav.url(PERSONAL + "m.ics"), guard=loopback)
    assert "ate@example.test" not in json.dumps(got, ensure_ascii=False)
    assert got["more_attendees"] == 1
    with pytest.raises(mailbox.MailError, match="cannot be shown"):
        cancel(calendar, cal_account, caldav)
    assert puts(caldav) == []


def test_an_own_address_that_only_lower_cases_to_ascii_is_not_ours(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    """`dav._addresses`: the Kelvin sign is not an ASCII "k", so a meeting
    organized by "kate" is not this mailbox's to cancel."""
    caldav.addresses = [f"mailto:{ADDRESS}", "mailto:\u212aate@example.test"]
    assert calendar.backend_for(cal_account, loopback).own_addresses() == {ADDRESS}
    caldav.add(
        PERSONAL + "m.ics",
        meeting().replace(
            f'ORGANIZER;CN="Alice":mailto:{ADDRESS}'.encode(),
            b"ORGANIZER:mailto:kate@example.test",
        ),
    )
    with pytest.raises(mailbox.MailError, match="not the organizer"):
        cancel(calendar, cal_account, caldav)
    assert puts(caldav) == []


# --- one attendee, however often it is listed -----------------------------------------


def shown(calendar: ModuleType, cal_account: Any, caldav: FakeCalDav) -> dict[str, Any]:
    got: dict[str, Any] = calendar.get_event(
        cal_account, caldav.url(PERSONAL + "m.ics"), guard=loopback
    )
    return got


def test_attendees_differing_only_by_case_or_mailto_spelling_are_one(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "m.ics",
        meeting(
            "ATTENDEE;CN=Bobby;PARTSTAT=ACCEPTED:MAILTO:Bob@Example.TEST",
            "ATTENDEE;PARTSTAT=ACCEPTED:Mailto: bob@example.test",
        ),
    )
    got = shown(calendar, cal_account, caldav)
    assert [(a["email"], a["name"], a["status"]) for a in got["attendees"]] == [
        (ADDRESS, "", "accepted"),
        ("bob@example.test", "Bob", "accepted"),
        ("carol@example.test", "", "needs-action"),
    ]
    assert "more_attendees" not in got
    # The approval names bob once, and that binds.
    cancel(calendar, cal_account, caldav)
    assert len(puts(caldav)) == 1


def test_a_repeated_attendee_line_is_shown_once_and_written_once(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "m.ics", meeting("ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:carol@example.test")
    )
    got = shown(calendar, cal_account, caldav)
    emails = [a["email"] for a in got["attendees"]]
    assert emails.count("carol@example.test") == 1 and "more_attendees" not in got
    update(calendar, cal_account, caldav, attendees=["bob@example.test", "carol@example.test"],
           remove_attendees=[])  # fmt: skip
    carols = [line for line in stored(caldav, "m.ics") if "carol@example.test" in line]
    assert len(carols) == 1


def test_repeated_attendees_never_push_others_out_of_the_approval(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    # 200 different attendees (this mailbox, bob, carol and 197 more) fill
    # what an event shows; bob's repeats must not hide anyone.
    others = [f"ATTENDEE:mailto:p{i}@example.test" for i in range(197)]
    repeats = ["ATTENDEE;PARTSTAT=ACCEPTED:mailto:BOB@example.test"] * 3
    caldav.add(PERSONAL + "m.ics", meeting(*repeats, *others))
    got = shown(calendar, cal_account, caldav)
    assert len(got["attendees"]) == 200 and "more_attendees" not in got
    assert "p196@example.test" in {a["email"] for a in got["attendees"]}


def test_conflicting_answers_of_one_attendee_read_as_not_answered(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "m.ics",
        meeting(
            "ATTENDEE;PARTSTAT=DECLINED;ROLE=NON-PARTICIPANT:mailto:bob@example.test",
            f"ATTENDEE;PARTSTAT=DECLINED:mailto:{ADDRESS.upper()}",
        ),
    )
    got = shown(calendar, cal_account, caldav)
    statuses = {a["email"]: a["status"] for a in got["attendees"]}
    # Accepted and declined at once: neither is claimed, and bob stays an
    # attendee whatever role the other line gives him.
    assert statuses["bob@example.test"] == "needs-action"
    assert got["my_status"] == "needs-action"
    assert len(got["attendees"]) == 3 and "more_attendees" not in got
    # Not taken as declined, so the time still counts as busy.
    busy = calendar.check_free_busy(
        cal_account, start="2026-12-10T08:00", end="2026-12-10T12:00", guard=loopback
    )
    assert busy["busy"] == [
        {"start": "2026-12-10T10:00:00+01:00", "end": "2026-12-10T11:00:00+01:00"}
    ]


def test_an_own_address_with_a_hidden_character_is_not_ours(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.addresses = [f"mailto:{ADDRESS}", "mailto:boss@exa\u202emple.test"]
    assert calendar.backend_for(cal_account, loopback).own_addresses() == {ADDRESS}


ALIAS = "alice.smith@example.test"


def test_an_alias_organizer_is_this_mailbox(
    calendar: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.addresses = [f"mailto:{ADDRESS}", f"mailto:{ALIAS}"]
    caldav.add(
        PERSONAL + "a.ics",
        calendar_object(
            vevent(
                "a-1",
                ":20261210T090000Z",
                ":20261210T100000Z",
                "Alias meeting",
                f"ORGANIZER:mailto:{ALIAS}",
                f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ALIAS}",
                "ATTENDEE;PARTSTAT=ACCEPTED:mailto:bob@example.test",
            )
        ),
    )
    result = cancel(
        calendar,
        cal_account,
        caldav,
        event_id=caldav.url(PERSONAL + "a.ics"),
        subject="Alias meeting",
        attendees=["bob@example.test", ALIAS],
    )
    assert result["event"]["status"] == "cancelled"
    busy = calendar.check_free_busy(
        cal_account,
        start="2026-12-10T08:00",
        end="2026-12-10T18:00",
        attendees=[ALIAS],
        guard=loopback,
    )
    assert busy["attendees"] == [{"email": ALIAS, "availability": "busy times above"}]
    calendar.create_event(
        cal_account,
        subject="X",
        start="2026-12-11T10:00",
        end="2026-12-11T11:00",
        attendees=[ALIAS, "bob@example.test"],
        guard=loopback,
    )
    body = lines(puts(caldav)[-1].body)
    assert [line for line in body if line.startswith("ATTENDEE")] == [
        "ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:bob@example.test"
    ]


def test_a_change_between_the_two_reads_is_a_conflict(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    caldav.bump_after_reads = 1
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        cancel(calendar, cal_account, caldav)
    assert puts(caldav) == []


@pytest.mark.parametrize(
    "variant",
    [
        "{base}/dav/cal/alice/personal/%6d.ics",  # "m", percent-encoded
        "{base}/dav/cal/alice/personal/m.ics?x=1",
        "{upper}/dav/cal/alice/personal/m.ics",  # another spelling of the host
        "{base}/dav/cal/alice/personal//m.ics",
    ],
)
def test_only_the_canonical_id_is_accepted(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav, variant: str
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting())
    base = caldav.url("").rstrip("/")
    event_id = variant.format(base=base, upper=base.replace("localhost", "LOCALHOST"))
    with pytest.raises(mailbox.MailError, match=r"not an event id|not in one of your calendars"):
        cancel(calendar, cal_account, caldav, event_id=event_id)
    assert puts(caldav) == []


def test_ids_with_escapes_are_issued_in_one_form(
    calendar: ModuleType, mailbox: ModuleType, cal_account: Any, caldav: FakeCalDav
) -> None:
    caldav.add(
        PERSONAL + "a%2bb.ics",
        calendar_object(vevent("p", ":20261210T090000Z", ":20261210T100000Z", "Plus")),
    )
    [event] = calendar.list_events(cal_account, start="2026-12-10", guard=loopback)["events"]
    assert event["id"] == caldav.url(PERSONAL + "a%2Bb.ics")
    got = calendar.get_event(cal_account, event["id"], guard=loopback)
    assert got["subject"] == "Plus"
    with pytest.raises(mailbox.MailError, match="not an event id"):
        calendar.get_event(cal_account, caldav.url(PERSONAL + "a%2bb.ics"), guard=loopback)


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
            "resources": [],
            "current_subject": "Tool meeting",
            "current_start": "2026-12-10T10:00",
        }
    )
    assert updated["event"]["start"] == "2026-12-10T12:00:00+01:00"
    cancelled = await handlers["calendar_cancel_event"](
        {
            "eventId": event_id,
            "subject": "Tool meeting",
            "start": "2026-12-10T12:00",
            "attendees": ["bob@example.test"],
            "resources": [],
        }
    )
    assert cancelled["event"]["status"] == "cancelled"


@pytest.mark.parametrize("name", ["calendar_update_event", "calendar_cancel_event"])
def test_the_approval_of_a_change_shows_the_rooms(tools: ModuleType, name: str) -> None:
    tool = next(t for t in tools.TOOLS if t.name == name)
    assert tool.input_schema["properties"]["resources"]["type"] == "array"
    # Required, so the call (and the card) always names the rooms; [] for none.
    assert "resources" in tool.input_schema["required"]
    assert "rooms" in tool.description


@pytest.mark.parametrize("name", ["calendar_update_event", "calendar_cancel_event"])
async def test_the_tools_need_the_rooms_as_a_list(
    tools: ModuleType, mailbox: ModuleType, caldav: FakeCalDav, cal_env: None, name: str
) -> None:
    args: dict[str, Any] = {
        "eventId": caldav.url(PERSONAL + "m.ics"),
        "subject": "X",
        "start": "2026-12-10T12:00",
        "end": "2026-12-10T13:00",
        "attendees": [],
        "current_subject": "X",
        "current_start": "2026-12-10T12:00",
    }
    with pytest.raises(mailbox.MailError, match="`resources` is required"):
        await tools.CALL_HANDLERS[name](args)
    with pytest.raises(mailbox.MailError, match="`resources` must be a list of rooms"):
        await tools.CALL_HANDLERS[name]({**args, "resources": [1]})
    assert puts(caldav) == []


async def test_the_tools_bind_the_rooms_they_were_given(
    tools: ModuleType, mailbox: ModuleType, caldav: FakeCalDav, cal_env: None
) -> None:
    caldav.add(PERSONAL + "m.ics", meeting(ROOM))
    args = {
        "eventId": caldav.url(PERSONAL + "m.ics"),
        "subject": "Kickoff",
        "start": "2026-12-10T10:00",
        "attendees": ["bob@example.test", "carol@example.test"],
        "resources": [],
    }
    with pytest.raises(mailbox.MailError, match="resources differ"):
        await tools.CALL_HANDLERS["calendar_cancel_event"](args)
    assert puts(caldav) == []
    cancelled = await tools.CALL_HANDLERS["calendar_cancel_event"]({**args, "resources": [ROOM_7]})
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
                "current_subject": "X",
                "current_start": "2026-12-10T12:00",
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
        current_subject="Live meeting",
        current_start=start,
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
        current_subject="Live meeting, moved",
        current_start=later,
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
            current_subject="Live series",
            current_start=start,
        )
