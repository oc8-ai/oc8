"""The calendar tools over JMAP Calendars: which backend a login gets, the
expanded query in UTC (split at the server's longest expansion), JSCalendar
read into the neutral event, creating with our own uid and server-side
scheduling, cancelling by status and never by destroy, conditional writes
(`ifInState`), answering with only our own participant, rights, recurring
events left alone, and other people's availability.

The server is `FakeJmapCalendar` (jmap_calendar_fake.py); the last tests run
against a real Stalwart (`stalwart_server`, skipped without Docker), once
over JMAP and once over its CalDAV."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

import pytest

from .caldav_fake import calendar_object, vevent
from .conftest import AGENT, ALICE, FakeHttps, FakeJmap, Stalwart
from .jmap_calendar_fake import ME, FakeJmapCalendar, invitation, meeting, participant
from .test_email_calendar_caldav import stalwart_put

BERLIN = "Europe/Berlin"


@pytest.fixture
def fake(https_server: FakeHttps) -> FakeJmapCalendar:
    return FakeJmapCalendar(https_server)


@pytest.fixture
def acct(mailbox: ModuleType, fake: FakeJmapCalendar) -> Any:
    return mailbox.Account.from_fields(fake.login(time_zone=BERLIN))


@pytest.fixture
def g() -> Callable[[str], list[str]]:
    """Every name the fake server answers to is on loopback."""
    return lambda host: ["127.0.0.1"]


def plain_meeting(**overrides: Any) -> dict[str, Any]:
    """`meeting()` without its room, so a write names no `resources`."""
    event = meeting(**overrides)
    event["participants"] = {k: v for k, v in event["participants"].items() if k != "room"}
    return event


def calendar_calls(fake: FakeJmap) -> list[str]:
    return [m for m in fake.methods() if m.startswith(("CalendarEvent/", "Principal/"))]


# --- which backend --------------------------------------------------------------------


def test_jmap_is_used_when_the_server_offers_calendars(
    calendar: ModuleType, jmap_calendar: ModuleType, acct: Any, g: Any
) -> None:
    assert isinstance(calendar.backend_for(acct, g), jmap_calendar.JmapCalendar)


def test_a_caldav_url_wins_over_jmap_calendars(
    calendar: ModuleType,
    caldav_calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    https_server: FakeHttps,
    g: Any,
) -> None:
    account = mailbox.Account.from_fields(
        fake.login(caldav_url="https://cloud.example.test/remote.php/dav/")
    )
    assert isinstance(calendar.backend_for(account, g), caldav_calendar.CalDavCalendar)
    assert not https_server.requests  # the JMAP session was not even asked for


def test_no_calendar_when_the_server_offers_none(
    calendar: ModuleType, mailbox: ModuleType, https_server: FakeHttps, g: Any
) -> None:
    plain = FakeJmap(https_server)
    account = mailbox.Account.from_fields(plain.login())
    with pytest.raises(mailbox.MailError, match="CalDAV URL"):
        calendar.list_calendars(account, guard=g)


# --- reading --------------------------------------------------------------------------


def test_only_subscribed_calendars_are_listed_with_their_rights(
    calendar: ModuleType, acct: Any, g: Any
) -> None:
    assert calendar.list_calendars(acct, guard=g) == [
        {"id": "C1", "name": "Personal", "writable": True, "color": "#3a87ad"},
        {"id": "C2", "name": "Holidays", "writable": False, "color": None},
    ]


def test_a_listing_sends_an_expanded_query_in_utc(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", meeting())
    result = calendar.list_events(acct, start="2026-12-10", end="2026-12-10", guard=g)
    queries = fake.queries()
    assert [q["filter"]["inCalendar"] for q in queries] == ["C1", "C2"]
    for query in queries:
        assert query["expandRecurrences"] is True
        assert query["filter"]["after"] == "2026-12-09T23:00:00Z"
        assert query["filter"]["before"] == "2026-12-10T23:00:00Z"
        assert query["sort"] == [{"property": "start", "isAscending": True}]
        assert "timeZone" not in query  # Stalwart would shift the UTC range by it
    [event] = result["events"]
    assert event["id"] == "E1"
    assert event["calendar_id"] == "C1"
    assert event["subject"] == "Kickoff"
    assert event["start"] == "2026-12-10T10:00:00+01:00"
    assert event["end"] == "2026-12-10T11:00:00+01:00"
    assert event["organizer"] == ME
    assert event["my_status"] == "accepted"
    assert {a["email"]: a["status"] for a in event["attendees"]} == {
        ME: "accepted",
        "bob@example.test": "accepted",
        "carol@example.test": "needs-action",
    }
    assert event["resources"] == ["Room 1"]
    assert event["recurring"] is False


def test_occurrences_come_back_one_by_one_and_unexpanded_series_get_a_note(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("S1", meeting(title="Standup", recurrenceRule={"frequency": "daily", "count": 3}))
    fake.put("S2", meeting(title="Weekly", recurrenceRules=[{"frequency": "weekly"}], uid="w@x"))
    result = calendar.list_events(acct, start="2026-12-10", end="2026-12-13", guard=g)
    by_id = {e["id"]: e for e in result["events"]}
    assert {"S1x0", "S1x1", "S1x2", "S2"} == set(by_id)
    assert all(e["recurring"] for e in by_id.values())
    assert by_id["S1x1"]["start"] == "2026-12-11T10:00:00+01:00"
    assert calendar.UNEXPANDED in result["notes"]


def test_all_day_events_and_free_time_are_read(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put(
        "D1",
        {"@type": "Event", "calendarIds": {"C1": True}, "title": "Holiday",
         "start": "2026-12-10T00:00:00", "showWithoutTime": True, "duration": "P2D",
         "freeBusyStatus": "free", "locations": {"l": {"@type": "Location", "name": "Home"}},
         "description": "Off"},
    )  # fmt: skip
    [event] = calendar.list_events(acct, start="2026-12-10", end="2026-12-10", guard=g)["events"]
    assert (event["start"], event["end"], event["all_day"]) == ("2026-12-10", "2026-12-12", True)
    assert (event["location"], event["body"]) == ("Home", "Off")
    busy = calendar.check_free_busy(acct, start="2026-12-10", end="2026-12-10", guard=g)
    assert busy["busy"] == []  # shown as free


def test_a_range_longer_than_the_server_expands_is_split(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.set_max_expand(10)
    fake.put("E1", meeting(start="2026-12-05T10:00:00"))
    fake.put("E2", meeting(start="2026-12-15T10:00:00", uid="m-2@x"))
    # Spans the boundary of the two windows: found by both, listed once.
    fake.put("E3", meeting(start="2026-12-10T22:30:00", duration="PT2H", uid="m-3@x"))
    result = calendar.list_events(
        acct, start="2026-12-01T00:00Z", end="2026-12-21T00:00Z", calendar_id="C1", guard=g
    )
    windows = [(q["filter"]["after"], q["filter"]["before"]) for q in fake.queries()]
    assert windows == [
        ("2026-12-01T00:00:00Z", "2026-12-11T00:00:00Z"),
        ("2026-12-11T00:00:00Z", "2026-12-21T00:00:00Z"),
    ]
    assert [e["id"] for e in result["events"]] == ["E1", "E3", "E2"]


def test_a_listing_is_cut_at_its_limit_with_a_note(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    for n in range(5):
        fake.put(f"E{n}", meeting(start=f"2026-12-1{n}T10:00:00", uid=f"{n}@x"))
    result = calendar.list_events(
        acct, start="2026-12-10", end="2026-12-16", limit=2, calendar_id="C1", guard=g
    )
    assert [e["id"] for e in result["events"]] == ["E0", "E1"]
    assert calendar.more_note(3) in result["notes"]


def test_text_goes_to_the_server_and_a_foreign_calendar_is_refused(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    calendar.list_events(acct, text="kick", calendar_id="C1", guard=g)
    assert fake.queries()[0]["filter"]["text"] == "kick"
    for bad in ("C3", "C9", "../C1"):
        with pytest.raises(mailbox.MailError, match="not one of your calendars"):
            calendar.list_events(acct, calendar_id=bad, guard=g)


def test_an_event_id_the_server_did_not_issue_is_refused_before_any_request(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    for bad in ("", "../E1", "E1#20261210", "a/b", "x" * 256, "E 1"):
        with pytest.raises(mailbox.MailError, match="not an event id"):
            calendar.get_event(acct, bad, guard=g)
    assert "CalendarEvent/get" not in fake.methods()
    with pytest.raises(mailbox.MailError, match="not found"):
        calendar.get_event(acct, "E404", guard=g)


def test_own_addresses_are_the_participant_identities_and_the_login(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.participant_identities.append(
        {"id": "PI2", "sendTo": {"imip": "mailto:Team@Example.test"}}
    )
    assert calendar.backend_for(acct, g).own_addresses() == {ME, "team@example.test"}


#: Right-to-left override, the tag character "A" and BEL.
SNEAKY = "\u202e\U000e0041\x07"


def test_the_servers_text_is_cleaned_of_hidden_and_control_characters(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.calendars[0]["name"] = f"Per{SNEAKY}sonal"
    event = meeting(title=f"Kick{SNEAKY}off", description=f"Line{SNEAKY} one\nLine two")
    event["participants"]["bob"]["name"] = f"Bo{SNEAKY}b"
    event["participants"]["room"]["name"] = f"Room{SNEAKY} 1"
    fake.put("E1", event)
    got = calendar.get_event(acct, "E1", guard=g)
    listed = calendar.list_calendars(acct, guard=g)
    shown = json.dumps([got, listed], ensure_ascii=False)
    for char in SNEAKY:
        assert char not in shown, repr(char)
    assert got["subject"] == "Kick off"
    assert got["body"] == "Line one\nLine two"
    assert {a["email"]: a["name"] for a in got["attendees"]}["bob@example.test"] == "Bo b"
    assert got["resources"] == ["Room 1"]
    assert listed[0]["name"] == "Per sonal"


def test_without_the_principals_capability_others_are_unknown_and_nothing_is_asked(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    del fake.session["capabilities"]["urn:ietf:params:jmap:principals"]
    fake.principals["P2"] = ("mailto:carol@example.test", [])
    result = calendar.check_free_busy(
        acct, start="2026-12-10T08:00", end="2026-12-10T18:00",
        attendees=["carol@example.test"], guard=g,
    )  # fmt: skip
    assert result["attendees"] == [{"email": "carol@example.test", "availability": "unknown"}]
    assert not [m for m in fake.methods() if m.startswith("Principal/")]


# --- free/busy -----------------------------------------------------------------------


def test_a_colleagues_availability_comes_from_the_server(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.principals["P2"] = (
        "mailto:carol@example.test",
        [("2026-12-10T09:00:00Z", "2026-12-10T10:00:00Z"),
         ("2026-12-10T09:30:00Z", "2026-12-10T11:00:00Z")],
    )  # fmt: skip
    result = calendar.check_free_busy(
        acct,
        start="2026-12-10T08:00",
        end="2026-12-10T18:00",
        attendees=[ME, "Carol@example.test", "dora@example.test"],
        guard=g,
    )
    answers = {a["email"]: a for a in result["attendees"]}
    assert answers[ME]["availability"] == "busy times above"
    assert answers["carol@example.test"]["busy"] == [
        {"start": "2026-12-10T10:00:00+01:00", "end": "2026-12-10T12:00:00+01:00"}
    ]
    assert answers["dora@example.test"] == {"email": "dora@example.test", "availability": "unknown"}
    assert "dora@example.test" in " ".join(result["notes"])
    assert "carol" not in " ".join(result["notes"])
    query = next(a for m, a in fake.calls if m == "Principal/query")
    assert query["filter"] == {"calendarAddress": "mailto:carol@example.test"}


def test_without_availability_others_stay_unknown(
    calendar: ModuleType, mailbox: ModuleType, https_server: FakeHttps, g: Any
) -> None:
    fake = FakeJmapCalendar(https_server, availability=False)
    account = mailbox.Account.from_fields(fake.login())
    result = calendar.check_free_busy(
        account, start="2026-12-10T08:00", end="2026-12-10T18:00",
        attendees=["carol@example.test"], guard=g,
    )  # fmt: skip
    assert result["attendees"] == [{"email": "carol@example.test", "availability": "unknown"}]
    assert not [m for m in fake.methods() if m.startswith("Principal/")]


def test_a_refused_directory_leaves_others_unknown(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.method_errors["Principal/query"] = "forbidden"
    result = calendar.check_free_busy(
        acct, start="2026-12-10T08:00", end="2026-12-10T18:00",
        attendees=["carol@example.test"], guard=g,
    )  # fmt: skip
    assert result["attendees"] == [{"email": "carol@example.test", "availability": "unknown"}]


# --- creating -------------------------------------------------------------------------


def test_create_writes_our_uid_and_lets_the_server_send_the_invitations(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    created = calendar.create_event(
        acct,
        subject="Plan\r\nX-INJECT:1",
        start="2026-12-10T10:00",
        end="2026-12-10T11:30",
        attendees=["Bob@Example.test", ME],
        location="Room\n2",
        body="Line 1\nLine 2\x07",
        guard=g,
    )
    [args] = fake.sets()
    assert args["sendSchedulingMessages"] is True
    [(_, event)] = args["create"].items()
    assert event["@type"] == "Event"
    assert event["uid"].endswith("@example.test")
    uuid.UUID(event["uid"].split("@")[0])
    assert event["calendarIds"] == {"C1": True}
    assert (event["start"], event["timeZone"], event["duration"]) == (
        "2026-12-10T10:00:00",
        BERLIN,
        "PT1H30M",
    )
    assert event["showWithoutTime"] is False
    assert event["title"] == "Plan X-INJECT:1"
    assert event["description"] == "Line 1\nLine 2"
    assert [loc["name"] for loc in event["locations"].values()] == ["Room 2"]
    assert event["replyTo"] == {"imip": f"mailto:{ME}"}
    assert event["organizerCalendarAddress"] == f"mailto:{ME}"
    people = list(event["participants"].values())
    owner = next(p for p in people if p["roles"].get("owner"))
    assert owner["roles"] == {"owner": True}
    assert owner["sendTo"] == {"imip": f"mailto:{ME}"}
    [bob] = [p for p in people if not p["roles"].get("owner")]
    assert bob["roles"] == {"attendee": True}
    assert bob["expectReply"] is True
    assert bob["participationStatus"] == "needs-action"
    assert bob["sendTo"] == {"imip": "mailto:bob@example.test"}
    assert bob["calendarAddress"] == "mailto:bob@example.test"
    assert created["invitations_sent"] is True
    assert created["id"] in fake.events
    assert created["event"]["attendees"][0]["email"] == "bob@example.test"


def test_an_all_day_event_without_attendees_invites_nobody(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    created = calendar.create_event(
        acct, subject="Off", start="2026-12-10", end="2026-12-12", guard=g
    )
    [(_, event)] = fake.sets()[0]["create"].items()
    assert (event["start"], event["showWithoutTime"], event["duration"]) == (
        "2026-12-10T00:00:00",
        True,
        "P2D",
    )
    assert event.get("timeZone") is None
    assert "participants" not in event
    assert created["invitations_sent"] is False
    assert created["event"]["all_day"] is True


def test_a_calendar_without_write_rights_is_refused(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    with pytest.raises(mailbox.MailError, match="read-only"):
        calendar.create_event(
            acct, subject="X", start="2026-12-10T10:00", end="2026-12-10T11:00",
            calendar_id="C2", guard=g,
        )  # fmt: skip
    fake.put("E1", plain_meeting(calendarIds={"C2": True}))
    with pytest.raises(mailbox.MailError, match="read-only"):
        calendar.cancel_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            attendees=["bob@example.test", "carol@example.test"], guard=g,
        )  # fmt: skip
    assert fake.sets() == []


def test_the_organizer_must_be_a_calendar_address_of_the_account(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.participant_identities[:] = [{"id": "PI9", "calendarAddress": "mailto:x@example.test"}]
    with pytest.raises(mailbox.MailError, match="not a calendar address"):
        calendar.create_event(
            acct, subject="X", start="2026-12-10T10:00", end="2026-12-10T11:00",
            attendees=["bob@example.test"], guard=g,
        )  # fmt: skip
    assert fake.sets() == []


# --- changing and cancelling ------------------------------------------------------------


def test_cancel_sets_the_status_and_never_destroys(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", plain_meeting())
    state = fake.cal_state
    result = calendar.cancel_event(
        acct,
        event_id="E1",
        subject="Kickoff",
        start="2026-12-10T10:00",
        attendees=["bob@example.test", "carol@example.test"],
        guard=g,
    )
    [args] = fake.sets()
    assert args["update"] == {"E1": {"status": "cancelled", "sequence": 3}}
    assert args["ifInState"] == state
    assert args["sendSchedulingMessages"] is True
    assert "destroy" not in args
    assert fake.events["E1"]["status"] == "cancelled"
    assert result["status"] == "cancelled"
    assert result["invitations_sent"] is True
    assert result["event"]["status"] == "cancelled"


def test_a_change_meanwhile_is_reported(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", plain_meeting())
    fake.race = True  # another client writes between our read and our write
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        calendar.cancel_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            attendees=["bob@example.test", "carol@example.test"], guard=g,
        )  # fmt: skip
    assert fake.events["E1"]["status"] == "confirmed"
    fake.race = False
    backend = calendar.backend_for(acct, g)
    _, stale = backend.event("E1")
    fake.put("E1", plain_meeting(title="Moved"))
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        backend.cancel("E1", stale, "")
    assert fake.events["E1"]["status"] == "confirmed"


def test_cancel_checks_what_was_approved(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", meeting())
    with pytest.raises(mailbox.MailError, match="Room 1"):
        calendar.cancel_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            attendees=["bob@example.test", "carol@example.test"], guard=g,
        )  # fmt: skip
    fake.put("E1", plain_meeting())
    with pytest.raises(mailbox.MailError, match="attendees differ"):
        calendar.cancel_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            attendees=["bob@example.test"], guard=g,
        )  # fmt: skip
    assert fake.sets() == []


def test_update_rewrites_the_participants_and_keeps_rooms(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", meeting())
    state = fake.cal_state
    result = calendar.update_event(
        acct,
        event_id="E1",
        subject="Kickoff, moved",
        start="2026-12-10T14:00",
        end="2026-12-10T15:00",
        attendees=["bob@example.test", "dave@example.test"],
        remove_attendees=["carol@example.test"],
        current_subject="Kickoff",
        current_start="2026-12-10T10:00",
        resources=["Room 1"],
        location="",
        guard=g,
    )
    [args] = fake.sets()
    assert args["ifInState"] == state and args["sendSchedulingMessages"] is True
    patch = args["update"]["E1"]
    assert patch["title"] == "Kickoff, moved"
    assert (patch["start"], patch["timeZone"], patch["duration"]) == (
        "2026-12-10T14:00:00",
        BERLIN,
        "PT1H",
    )
    assert patch["sequence"] == 3
    assert patch["locations"] is None
    assert "description" not in patch
    people = patch["participants"]
    old = meeting()["participants"]
    assert people["me"] == old["me"]
    assert people["room"] == old["room"]
    assert "carol" not in people
    # A new time asks the ones who stay again.
    assert people["bob"]["participationStatus"] == "needs-action"
    assert people["bob"]["expectReply"] is True
    [dave] = [p for k, p in people.items() if k not in old]
    assert dave["sendTo"] == {"imip": "mailto:dave@example.test"}
    assert result["invitations_sent"] is True
    assert result["event"]["resources"] == ["Room 1"]


def _write(calendar: ModuleType, acct: Any, g: Any, write: str, resources: list[str]) -> Any:
    if write == "cancel":
        return calendar.cancel_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            attendees=["bob@example.test", "carol@example.test"], resources=resources, guard=g,
        )  # fmt: skip
    return calendar.update_event(
        acct, event_id="E1", subject="Kickoff", start="2026-12-10T14:00",
        end="2026-12-10T15:00", attendees=["bob@example.test", "carol@example.test"],
        current_subject="Kickoff", current_start="2026-12-10T10:00", resources=resources,
        guard=g,
    )  # fmt: skip


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_write_must_name_the_rooms_it_reaches(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    write: str,
) -> None:
    fake.put("E1", meeting())
    # Without them, the approval would not show the room that takes the change.
    with pytest.raises(mailbox.MailError, match="resources differ") as caught:
        _write(calendar, acct, g, write, [])
    assert 'resources ["Room 1"]' in str(caught.value)
    assert fake.sets() == []
    # Spacing aside, the name must be as shown: the card shows it exactly.
    with pytest.raises(mailbox.MailError, match="resources differ"):
        _write(calendar, acct, g, write, ["room 1"])
    assert fake.sets() == []
    result = _write(calendar, acct, g, write, [" Room   1 "])
    assert result["event"]["resources"] == ["Room 1"]
    assert len(fake.sets()) == 1


def _room(name: str, uri: str) -> dict[str, Any]:
    return {
        "@type": "Participant",
        "kind": "location",
        "name": name,
        "roles": {"attendee": True},
        "sendTo": {"other": uri},
    }


@pytest.mark.parametrize("write", ["update", "cancel"])
@pytest.mark.parametrize(
    "rooms",
    [
        pytest.param(
            {
                "room": _room("Room 1", "urn:uuid:room-1"),
                "room2": _room("Room 2", "urn:uuid:room-2"),
            },
            id="added",
        ),
        pytest.param({}, id="removed"),
        pytest.param({"room": _room("Room 2", "urn:uuid:room-2")}, id="swapped"),
    ],
)
def test_a_changed_room_set_refuses_the_write(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    write: str,
    rooms: dict[str, Any],
) -> None:
    event = plain_meeting()
    event["participants"].update(rooms)
    fake.put("E1", event)
    with pytest.raises(mailbox.MailError, match="resources differ"):
        _write(calendar, acct, g, write, ["Room 1"])
    assert fake.sets() == []


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_jmap_room_is_bound_by_its_whole_label(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    write: str,
) -> None:
    event = plain_meeting()
    event["participants"]["room"] = _room("CEO office <urn:uuid:x>", "urn:uuid:x")
    fake.put("E1", event)
    for given in ("Small room <urn:uuid:x>", "urn:uuid:x"):
        with pytest.raises(mailbox.MailError, match="resources differ"):
            _write(calendar, acct, g, write, [given])
    assert fake.sets() == []
    _write(calendar, acct, g, write, ["CEO office <urn:uuid:x>"])
    assert len(fake.sets()) == 1


@pytest.mark.parametrize("write", ["update", "cancel"])
def test_a_room_that_cannot_be_shown_refuses_the_write(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    write: str,
) -> None:
    event = meeting()
    # The room's address has a hidden character: it cannot be shown.
    event["participants"]["room"]["calendarAddress"] = "mailto:room\u202e1@example.test"
    fake.put("E1", event)
    with pytest.raises(mailbox.MailError, match="cannot be shown"):
        _write(calendar, acct, g, write, ["Room 1"])
    assert fake.sets() == []


def test_recurring_events_and_occurrences_are_read_only(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("S1", plain_meeting(recurrenceRule={"frequency": "daily", "count": 2}))
    for event_id in ("S1", "S1x1"):
        with pytest.raises(mailbox.MailError, match="recurring"):
            calendar.cancel_event(
                acct, event_id=event_id, subject="Kickoff", start="2026-12-10T10:00",
                attendees=["bob@example.test", "carol@example.test"], guard=g,
            )  # fmt: skip
        with pytest.raises(mailbox.MailError, match="recurring"):
            calendar.update_event(
                acct, event_id=event_id, subject="Kickoff", start="2026-12-10T10:00",
                end="2026-12-10T11:00", attendees=["bob@example.test", "carol@example.test"],
                current_subject="Kickoff", current_start="2026-12-10T10:00", guard=g,
            )  # fmt: skip
    assert calendar.get_event(acct, "S1x1", guard=g)["start"] == "2026-12-11T10:00:00+01:00"
    assert fake.sets() == []


def test_only_the_organizer_may_change(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("I1", invitation())
    with pytest.raises(mailbox.MailError, match="not the organizer"):
        calendar.cancel_event(
            acct, event_id="I1", subject="Budget review", start="2026-12-11T13:00Z",
            attendees=["carol@example.test"], guard=g,
        )  # fmt: skip


# --- answering ------------------------------------------------------------------------


def test_respond_patches_only_our_participant(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("I1", invitation())
    state = fake.cal_state
    result = calendar.respond_to_invite(
        acct,
        event_id="I1",
        response="tentative",
        subject="Budget review",
        start="2026-12-11T13:00Z",
        organizer="bob@example.test",
        guard=g,
    )
    [args] = fake.sets()
    assert args["update"] == {"I1": {"participants/p-me/participationStatus": "tentative"}}
    assert args["ifInState"] == state and args["sendSchedulingMessages"] is True
    assert result["event"]["my_status"] == "tentative"
    assert result["invitations_sent"] is True
    people = fake.events["I1"]["participants"]
    assert people["p-carol"]["participationStatus"] == "needs-action"


def test_respond_refuses_an_occurrence_wrong_organizer_and_no_invitation(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("I1", invitation(recurrenceRule={"frequency": "daily", "count": 2}))
    with pytest.raises(mailbox.MailError, match="series id `I1`"):
        calendar.respond_to_invite(
            acct, event_id="I1x1", response="accept", subject="Budget review",
            start="2026-12-12T13:00Z", organizer="bob@example.test", guard=g,
        )  # fmt: skip
    with pytest.raises(mailbox.MailError, match="organizer differ"):
        calendar.respond_to_invite(
            acct, event_id="I1", response="accept", subject="Budget review",
            start="2026-12-11T13:00Z", organizer="eve@example.test", guard=g,
        )  # fmt: skip
    other = invitation()
    other["participants"] = {"o": participant("bob@example.test", roles={"owner": True})}
    fake.put("I2", other)
    with pytest.raises(mailbox.MailError, match="not invited"):
        calendar.respond_to_invite(
            acct, event_id="I2", response="accept", subject="Budget review",
            start="2026-12-11T13:00Z", organizer="bob@example.test", guard=g,
        )  # fmt: skip
    assert fake.sets() == []


# --- the tools ------------------------------------------------------------------------


@pytest.fixture
def jmap_cal_env(fake: FakeJmapCalendar, mailbox: ModuleType, monkeypatch: Any) -> None:
    values = fake.login(time_zone=BERLIN)
    for env_name, field in mailbox.ENV_FIELDS.items():
        if field in values:
            monkeypatch.setenv(env_name, values[field])
        else:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("OC8_MCP_EMAIL_ALLOWED_PRIVATE", "localhost")


async def test_the_tools_use_jmap_calendars(
    tools: ModuleType, fake: FakeJmapCalendar, jmap_cal_env: None
) -> None:
    handlers = tools.CALL_HANDLERS
    created = await handlers["calendar_create_event"](
        {"subject": "Tool meeting", "start": "2026-12-10T10:00", "end": "2026-12-10T11:00",
         "attendees": ["bob@example.test"]}
    )  # fmt: skip
    listed = await handlers["calendar_list_events"]({"start": "2026-12-10", "end": "2026-12-10"})
    assert [e["id"] for e in listed["events"]] == [created["id"]]
    cancelled = await handlers["calendar_cancel_event"](
        {"eventId": created["id"], "subject": "Tool meeting", "start": "2026-12-10T10:00",
         "attendees": ["bob@example.test"], "resources": []}
    )  # fmt: skip
    assert cancelled["event"]["status"] == "cancelled"
    assert not any("destroy" in args for args in fake.sets())


# --- a real server --------------------------------------------------------------------


def _live_account(mailbox: ModuleType, stalwart: Stalwart, user: dict[str, str], dav: bool) -> Any:
    extra = {"caldav_url": stalwart.base} if dav else {}
    return mailbox.Account.from_fields(stalwart.fields(user, time_zone=BERLIN, **extra))


def _wait(check: Callable[[], Any], what: str, timeout: float = 30) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not happen in {timeout:.0f} s")
        time.sleep(0.5)


@pytest.mark.parametrize("over", ["jmap", "caldav"])
def test_stalwart_invites_answers_and_cancels(
    over: str,
    stalwart: Stalwart,
    calendar: ModuleType,
    mailbox: ModuleType,
    jmap_calendar: ModuleType,
    caldav_calendar: ModuleType,
) -> None:
    agent = _live_account(mailbox, stalwart, AGENT, over == "caldav")
    alice = _live_account(mailbox, stalwart, ALICE, over == "caldav")
    kind = jmap_calendar.JmapCalendar if over == "jmap" else caldav_calendar.CalDavCalendar
    assert isinstance(calendar.backend_for(agent, None), kind)
    day = datetime(2027, 3, 3, 9, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 300)
    start, end = day.isoformat(), (day + timedelta(hours=1)).isoformat()
    title = f"Live {over} {uuid.uuid4().hex[:8]}"
    created = calendar.create_event(
        agent, subject=title, start=start, end=end, attendees=[ALICE["address"]]
    )
    assert created["invitations_sent"] is True
    event_id = created["id"]
    window = {"start": (day - timedelta(hours=1)).isoformat(), "end": end}

    def alices_copy() -> dict[str, Any] | None:
        found = calendar.list_events(alice, **window)["events"]
        return next((e for e in found if e["subject"] == title), None)

    invited = _wait(alices_copy, "alice's invitation")
    assert invited["organizer"] == AGENT["address"]
    assert invited["my_status"] == "needs-action"
    calendar.respond_to_invite(
        alice,
        event_id=invited["id"],
        response="accept",
        subject=title,
        start=start,
        organizer=AGENT["address"],
    )

    def accepted() -> bool:
        got = calendar.get_event(agent, event_id)
        return {a["email"]: a["status"] for a in got["attendees"]}.get(ALICE["address"]) == (
            "accepted"
        )

    _wait(accepted, "the organizer seeing alice's answer")
    cancelled = calendar.cancel_event(
        agent, event_id=event_id, subject=title, start=start, attendees=[ALICE["address"]]
    )
    assert cancelled["event"]["status"] == "cancelled"
    _wait(
        lambda: calendar.get_event(alice, invited["id"])["status"] == "cancelled",
        "alice's copy being cancelled",
    )


def test_stalwart_over_jmap_expands_and_refuses_series_and_stale_writes(
    stalwart: Stalwart, calendar: ModuleType, mailbox: ModuleType, dav: ModuleType
) -> None:
    agent = _live_account(mailbox, stalwart, AGENT, dav=False)
    day = datetime(2027, 3, 3, 9, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 300)
    stamp = day.strftime("%Y%m%dT%H%M%SZ")
    until = (day + timedelta(minutes=30)).strftime("%Y%m%dT%H%M%SZ")
    title = f"Live series {uuid.uuid4().hex[:8]}"
    stalwart_put(
        dav,
        _live_account(mailbox, stalwart, AGENT, dav=True),
        calendar_object(vevent(uuid.uuid4().hex, f":{stamp}", f":{until}", title,
                               "RRULE:FREQ=DAILY;COUNT=3")),
    )  # fmt: skip
    window = {"start": day.isoformat(), "end": (day + timedelta(days=3)).isoformat()}
    # Filtered here, as the CalDAV test does: the server's text index may
    # not have the new series yet.
    listed = calendar.list_events(agent, **window)
    series = [e for e in listed["events"] if e["subject"] == title]
    assert len(series) == 3 and all(e["recurring"] for e in series)
    # The server's own text filter finds it once its index caught up.
    _wait(
        lambda: len(
            [e for e in calendar.list_events(agent, **window, text=title)["events"]
             if e["subject"] == title]
        ) == 3,
        "the text query finding the series",
    )  # fmt: skip
    second = series[1]
    assert calendar.get_event(agent, second["id"])["start"] == second["start"]
    with pytest.raises(mailbox.MailError, match="recurring"):
        calendar.cancel_event(
            agent, event_id=second["id"], subject=title, start=second["start"], attendees=[]
        )

    created = calendar.create_event(
        agent, subject="Stale", start=day.isoformat(), end=(day + timedelta(hours=1)).isoformat()
    )
    backend = calendar.backend_for(agent, None)
    _, stale = backend.event(created["id"])
    calendar.create_event(
        agent, subject="Other", start=day.isoformat(), end=(day + timedelta(hours=1)).isoformat()
    )
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        calendar.backend_for(agent, None).cancel(created["id"], stale, "")
    # Stalwart refuses directory queries by default: others stay unknown.
    busy = calendar.check_free_busy(
        agent, start=day.isoformat(), end=(day + timedelta(hours=2)).isoformat(),
        attendees=[ALICE["address"]],
    )  # fmt: skip
    assert busy["attendees"][0]["availability"] == "unknown"
    assert busy["busy"]


# --- fix round: what the approval card shows is all that is written -----------------------

CANCEL = {"subject": "Kickoff", "start": "2026-12-10T10:00"}
BOTH = ["bob@example.test", "carol@example.test"]


def _refused_writes(
    calendar: ModuleType, mailbox: ModuleType, acct: Any, g: Any, match: str
) -> None:
    with pytest.raises(mailbox.MailError, match=match):
        calendar.cancel_event(acct, event_id="E1", attendees=BOTH, guard=g, **CANCEL)
    with pytest.raises(mailbox.MailError, match=match):
        calendar.update_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            end="2026-12-10T11:00", attendees=BOTH, current_subject="Kickoff",
            current_start="2026-12-10T10:00", guard=g,
        )  # fmt: skip


def test_a_master_with_only_overrides_is_recurring(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    overrides = {"2026-12-17T10:00:00": {"title": "Kickoff, later"}}
    fake.put("E1", plain_meeting(recurrenceOverrides=overrides))
    assert calendar.get_event(acct, "E1", guard=g)["recurring"] is True
    _refused_writes(calendar, mailbox, acct, g, "recurring")
    assert fake.sets() == []


def test_a_recurrence_id_without_a_base_event_is_recurring(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", plain_meeting(recurrenceId="2026-12-10T10:00:00"))
    assert calendar.get_event(acct, "E1", guard=g)["recurring"] is True
    _refused_writes(calendar, mailbox, acct, g, "recurring")
    assert fake.sets() == []


def test_a_participant_whose_address_forms_disagree_is_not_shown_and_blocks_writes(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    event = plain_meeting()
    event["participants"]["bob"]["sendTo"] = {"imip": "mailto:mallory@example.test"}
    fake.put("E1", event)
    shown = calendar.get_event(acct, "E1", guard=g)
    assert "bob@example.test" not in {a["email"] for a in shown["attendees"]}
    assert "mallory@example.test" not in {a["email"] for a in shown["attendees"]}
    assert shown["more_attendees"] == 1
    _refused_writes(calendar, mailbox, acct, g, "cannot be shown")
    assert fake.sets() == []


def test_participants_sharing_an_address_block_writes(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    event = plain_meeting()
    event["participants"]["bob2"] = participant("bob@example.test", status="declined")
    fake.put("E1", event)
    assert calendar.get_event(acct, "E1", guard=g)["more_attendees"] == 1
    _refused_writes(calendar, mailbox, acct, g, "cannot be shown")
    assert fake.sets() == []


def test_respond_refuses_an_invitation_with_two_organizers(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("I1", invitation(replyTo={"imip": "mailto:eve@example.test"}))
    with pytest.raises(mailbox.MailError, match="two different organizers"):
        calendar.respond_to_invite(
            acct, event_id="I1", response="accept", subject="Budget review",
            start="2026-12-11T13:00Z", organizer="bob@example.test", guard=g,
        )  # fmt: skip
    assert fake.sets() == []


#: A right-to-left override, a tag character and a zero-width space.
HIDDEN_CHARS = ["\u202e", "\U000e0041", "\u200b"]


@pytest.mark.parametrize("char", HIDDEN_CHARS)
def test_an_attendee_address_with_a_hidden_character_is_not_shown_and_blocks_writes(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    char: str,
) -> None:
    event = plain_meeting()
    event["participants"]["bob"] = participant(f"bob@exa{char}mple.test", status="accepted")
    fake.put("E1", event)
    shown = calendar.get_event(acct, "E1", guard=g)
    assert "bob@" not in json.dumps(shown, ensure_ascii=False)
    assert shown["more_attendees"] == 1 and shown["resources"] == []
    _refused_writes(calendar, mailbox, acct, g, "cannot be shown")
    assert fake.sets() == []


@pytest.mark.parametrize("char", HIDDEN_CHARS)
def test_an_organizer_address_with_a_hidden_character_blocks_every_write(
    calendar: ModuleType,
    mailbox: ModuleType,
    fake: FakeJmapCalendar,
    acct: Any,
    g: Any,
    char: str,
) -> None:
    # The owner participant is this mailbox, but the organizer field is unclear.
    fake.put("E1", plain_meeting(organizerCalendarAddress=f"mailto:agent@exa{char}mple.test"))
    shown = calendar.get_event(acct, "E1", guard=g)
    assert char not in json.dumps(shown, ensure_ascii=False)
    assert shown["organizer"] == ""
    _refused_writes(calendar, mailbox, acct, g, "organizer")
    fake.put(
        "I1",
        invitation(
            organizerCalendarAddress=f"mailto:bob@exa{char}mple.test",
            replyTo={"imip": "mailto:bob@example.test"},
        ),
    )
    with pytest.raises(mailbox.MailError, match="organizer"):
        calendar.respond_to_invite(
            acct, event_id="I1", response="accept", subject="Budget review",
            start="2026-12-11T13:00Z", organizer="bob@example.test", guard=g,
        )  # fmt: skip
    assert fake.sets() == []


def test_an_address_that_only_lower_cases_to_ascii_is_hidden_and_blocks_writes(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    # The Kelvin sign lower-cases to an ASCII "k": checked before lower-casing.
    event = plain_meeting()
    event["participants"]["bob"] = participant("\u212aate@example.test", status="accepted")
    fake.put("E1", event)
    shown = calendar.get_event(acct, "E1", guard=g)
    assert "ate@example.test" not in json.dumps(shown, ensure_ascii=False)
    assert shown["more_attendees"] == 1
    _refused_writes(calendar, mailbox, acct, g, "cannot be shown")
    assert fake.sets() == []


def test_an_identity_address_with_a_hidden_character_is_not_ours(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.participant_identities.append(
        {"id": "PI2", "name": "Agent", "calendarAddress": "mailto:boss@exa\u202emple.test"}
    )
    assert calendar.backend_for(acct, g).own_addresses() == {ME}


def test_a_calendar_colour_must_be_a_hex_colour(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.calendars[1]["color"] = "red;\u202e background: url(x)"
    colours = [c["color"] for c in calendar.list_calendars(acct, guard=g)]
    assert colours == ["#3a87ad", None]


def test_server_ids_with_other_characters_are_skipped(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.calendars.append(
        {"id": "C\u202e4", "name": "Odd", "color": None, "isSubscribed": True,
         "myRights": dict(fake.calendars[0]["myRights"])}
    )  # fmt: skip
    assert [c["id"] for c in calendar.list_calendars(acct, guard=g)] == ["C1", "C2"]
    fake.put("E1", meeting())
    fake.put("E\u200b2", meeting(uid="m-2@x"))
    result = calendar.list_events(
        acct, start="2026-12-10", end="2026-12-11", calendar_id="C1", guard=g
    )
    assert [e["id"] for e in result["events"]] == ["E1"]
    assert "1 event(s) could not be read and are left out." in result["notes"]


def test_mail_participants_in_other_roles_are_shown_as_attendees(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    event = plain_meeting()
    event["participants"]["co"] = participant("dave@example.test", roles={"owner": True})
    event["participants"]["ct"] = participant("erin@example.test", roles={"contact": True})
    fake.put("E1", event)
    shown = {a["email"] for a in calendar.get_event(acct, "E1", guard=g)["attendees"]}
    assert {"dave@example.test", "erin@example.test"} <= shown
    with pytest.raises(mailbox.MailError, match="attendees differ"):
        calendar.cancel_event(acct, event_id="E1", attendees=BOTH, guard=g, **CANCEL)
    with pytest.raises(mailbox.MailError, match="remove_attendees"):
        calendar.update_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            end="2026-12-10T11:00", attendees=BOTH, current_subject="Kickoff",
            current_start="2026-12-10T10:00", guard=g,
        )  # fmt: skip
    calendar.update_event(
        acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
        end="2026-12-10T11:00", attendees=BOTH, current_subject="Kickoff",
        current_start="2026-12-10T10:00",
        remove_attendees=["dave@example.test", "erin@example.test"], guard=g,
    )  # fmt: skip
    people = fake.sets()[0]["update"]["E1"]["participants"]
    assert "co" not in people and "ct" not in people


def test_a_comment_is_refused_before_any_write(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", plain_meeting())
    fake.put("I1", invitation())
    with pytest.raises(mailbox.MailError, match="comments cannot be sent over JMAP"):
        calendar.cancel_event(
            acct, event_id="E1", attendees=BOTH, comment="Sorry", guard=g, **CANCEL
        )
    with pytest.raises(mailbox.MailError, match="comments cannot be sent over JMAP"):
        calendar.update_event(
            acct, event_id="E1", subject="Kickoff", start="2026-12-10T10:00",
            end="2026-12-10T11:00", attendees=BOTH, current_subject="Kickoff",
            current_start="2026-12-10T10:00", comment="Moved", guard=g,
        )  # fmt: skip
    with pytest.raises(mailbox.MailError, match="comments cannot be sent over JMAP"):
        calendar.respond_to_invite(
            acct, event_id="I1", response="decline", subject="Budget review",
            start="2026-12-11T13:00Z", organizer="bob@example.test", comment="No", guard=g,
        )  # fmt: skip
    assert fake.sets() == []


def test_answering_your_own_event_reaches_nobody(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.put("E1", plain_meeting())
    result = calendar.respond_to_invite(
        acct, event_id="E1", response="tentative", subject="Kickoff",
        start="2026-12-10T10:00", organizer=ME, guard=g,
    )  # fmt: skip
    assert result["invitations_sent"] is False


def test_server_window_sizes_are_bounded(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    caps = fake.session["accounts"]["A1"]["accountCapabilities"]
    caps["urn:ietf:params:jmap:calendars"]["maxExpandedQueryDuration"] = "PT1M"
    fake.max_expand = 1
    calendar.list_events(acct, start="2026-12-01", end="2026-12-30", calendar_id="C1", guard=g)
    assert len(fake.queries()) == 30  # at least a day per window
    with pytest.raises(mailbox.MailError, match=r"2026-12-01.*shorter range"):
        calendar.list_events(acct, start="2026-12-01", end="2027-03-10", guard=g)
    caps["urn:ietf:params:jmap:calendars"]["maxExpandedQueryDuration"] = "P52W1D"
    fake.max_expand = 365
    caps["urn:ietf:params:jmap:principals:availability"]["maxAvailabilityDuration"] = "PT1S"
    fake.principals["P2"] = ("mailto:carol@example.test", [])
    with pytest.raises(mailbox.MailError, match="shorter range"):
        calendar.check_free_busy(
            acct, start="2026-12-01", end="2027-03-10", attendees=["carol@example.test"],
            guard=g,
        )  # fmt: skip


def test_availability_goes_to_the_person_the_principal_really_is(
    calendar: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    fake.principals["P2"] = (
        "mailto:carol@example.test",
        [("2026-12-10T09:00:00Z", "2026-12-10T10:00:00Z")],
    )
    fake.principals["P3"] = (
        "mailto:erin@example.test",
        [("2026-12-10T13:00:00Z", "2026-12-10T14:00:00Z")],
    )
    fake.principals["P4"] = (
        "mailto:frank@example.test",
        [("2026-12-10T15:00:00Z", "2026-12-10T16:00:00Z")],
    )
    fake.principal_emails["P4"] = "mallory@example.test"  # the directory answers for someone else
    result = calendar.check_free_busy(
        acct, start="2026-12-10T08:00", end="2026-12-10T18:00",
        attendees=["erin@example.test", "frank@example.test", "carol@example.test"], guard=g,
    )  # fmt: skip
    answers = {a["email"]: a for a in result["attendees"]}
    assert answers["carol@example.test"]["busy"][0]["start"] == "2026-12-10T10:00:00+01:00"
    assert answers["erin@example.test"]["busy"][0]["start"] == "2026-12-10T14:00:00+01:00"
    assert answers["frank@example.test"]["availability"] == "unknown"


def test_free_busy_attendees_and_the_text_filter_are_checked(
    calendar: ModuleType, mailbox: ModuleType, fake: FakeJmapCalendar, acct: Any, g: Any
) -> None:
    with pytest.raises(mailbox.MailError, match="not a valid email address"):
        calendar.check_free_busy(
            acct, start="2026-12-10T08:00", end="2026-12-10T18:00",
            attendees=["carol@example.test\r\nX"], guard=g,
        )  # fmt: skip
    with pytest.raises(mailbox.MailError, match="at most 500"):
        calendar.list_events(acct, text="x" * 501, guard=g)
    assert not [m for m in fake.methods() if m.startswith(("CalendarEvent/", "Principal/"))]
