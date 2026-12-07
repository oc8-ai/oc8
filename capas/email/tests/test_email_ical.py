"""iCalendar and vCard content lines (RFC 5545 §3.1, RFC 6350 §3.3): real
Nextcloud, iCloud and Outlook events survive a round trip unchanged but for
the folding, text the agent writes can never add a property, folding keeps
UTF-8 intact, times and time zones read as the server meant them, and bad
input of any kind is a clean `MailError`."""

from __future__ import annotations

import random
import re
import time
import zoneinfo
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest

MB = 1024 * 1024
BERLIN = ZoneInfo("Europe/Berlin")


def _ics(*lines: str) -> bytes:
    return ("\r\n".join(lines) + "\r\n").encode()


def _unfold(data: bytes) -> bytes:
    return re.sub(rb"\r\n[ \t]", b"", data)


NEXTCLOUD = _ics(
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "CALSCALE:GREGORIAN",
    "PRODID:-//IDN nextcloud.com//Calendar app 4.6.0//EN",
    "BEGIN:VTIMEZONE",
    "TZID:Europe/Berlin",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    "CREATED:20261201T090000Z",
    "DTSTAMP:20261201T090500Z",
    "LAST-MODIFIED:20261201T090500Z",
    "SEQUENCE:2",
    "UID:3f8b2c1e-7d4a-4e1b-9c2f-8a6d5e4b3c2a",
    "DTSTART;TZID=Europe/Berlin:20261210T140000",
    "DTEND;TZID=Europe/Berlin:20261210T150000",
    "STATUS:CONFIRMED",
    "SUMMARY:Planung Q1\\, Budget & Ziele",
    "LOCATION:Raum 3\\; Gebäude B",
    "DESCRIPTION:Agenda:\\n1. Rückblick\\n2. Planung für das nächste Quartal mit a",
    " llen Teams und einer sehr langen Zeile",
    "ORGANIZER;CN=Anna Schmidt:mailto:anna@example.org",
    "ATTENDEE;CN=Bob Meier;CUTYPE=INDIVIDUAL;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PART",
    " ICIPANT;RSVP=TRUE;SCHEDULE-STATUS=1.1:mailto:bob@example.org",
    "X-NC-GROUP-ID:0",
    "BEGIN:VALARM",
    "ACTION:DISPLAY",
    "DESCRIPTION:This is an event reminder",
    "TRIGGER;RELATED=START:-PT15M",
    "END:VALARM",
    "END:VEVENT",
    "END:VCALENDAR",
)

ICLOUD = _ics(
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//Apple Inc.//iCloud Web Calendar//EN",
    "CALSCALE:GREGORIAN",
    "BEGIN:VTIMEZONE",
    "TZID:America/New_York",
    "X-LIC-LOCATION:America/New_York",
    "BEGIN:STANDARD",
    "DTSTART:18831118T120358",
    "RDATE:18831118T120358",
    "TZNAME:EST",
    "TZOFFSETFROM:-045602",
    "TZOFFSETTO:-0500",
    "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    'ATTENDEE;CN="Carol Jones";CUTYPE=INDIVIDUAL;EMAIL="carol@icloud.com";PARTS',
    " TAT=ACCEPTED;ROLE=CHAIR:mailto:carol@icloud.com",
    'ATTENDEE;CN="Dave, Jr.";CUTYPE=INDIVIDUAL;EMAIL="dave@example.com";PARTSTA',
    ' T=NEEDS-ACTION;RSVP=TRUE;SCHEDULE-STATUS="1.2,2.0":mailto:dave@example.com',
    "DTEND;TZID=America/New_York:20261211T110000",
    "DTSTAMP:20261201T120000Z",
    "DTSTART;TZID=America/New_York:20261211T100000",
    "LAST-MODIFIED:20261201T120000Z",
    'ORGANIZER;CN="Carol Jones";EMAIL="carol@icloud.com":mailto:carol@icloud.c',
    " om",
    "SEQUENCE:0",
    "SUMMARY:Coffee ☕ with Dave",
    "UID:A1B2C3D4-E5F6-7890-ABCD-EF1234567890",
    "X-APPLE-TRAVEL-ADVISORY-BEHAVIOR:AUTOMATIC",
    'X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-ADDRESS="1 Main St\\nNew York";X-A',
    ' PPLE-RADIUS=70;X-TITLE="Blue Bottle":geo:40.7,-74.0',
    "BEGIN:VALARM",
    "ACTION:AUDIO",
    "TRIGGER:-PT30M",
    "X-WR-ALARMUID:7E0C3A9B-1111-2222-3333-444455556666",
    "ATTACH;VALUE=URI:Basso",
    "END:VALARM",
    "END:VEVENT",
    "END:VCALENDAR",
)

OUTLOOK = _ics(
    "BEGIN:VCALENDAR",
    "METHOD:REQUEST",
    "PRODID:Microsoft Exchange Server 2010",
    "VERSION:2.0",
    "BEGIN:VTIMEZONE",
    "TZID:W. Europe Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16010101T030000",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010101T020000",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    "ORGANIZER;CN=Erika Muster:mailto:erika@contoso.com",
    "ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE;CN=Frank Tes",
    " t:mailto:frank@example.com",
    "DESCRIPTION;LANGUAGE=de-DE:\\n",
    "UID:040000008200E00074C5B7101A82E00800000000A0B1C2D3E4F5DA0100000000000000",
    " 0010000000F1E2D3C4B5A69788",
    "SUMMARY;LANGUAGE=de-DE:Projekt-Review",
    "DTSTART;TZID=W. Europe Standard Time:20261214T090000",
    "DTEND;TZID=W. Europe Standard Time:20261214T100000",
    "CLASS:PUBLIC",
    "PRIORITY:5",
    "DTSTAMP:20261201T080000Z",
    "TRANSP:OPAQUE",
    "STATUS:CONFIRMED",
    "SEQUENCE:0",
    "LOCATION;LANGUAGE=de-DE:Microsoft Teams-Besprechung",
    "X-MICROSOFT-CDO-APPT-SEQUENCE:0",
    "X-MICROSOFT-CDO-BUSYSTATUS:TENTATIVE",
    "X-MICROSOFT-CDO-ALLDAYEVENT:FALSE",
    "X-MICROSOFT-DONOTFORWARDMEETING:FALSE",
    "BEGIN:VALARM",
    "DESCRIPTION:REMINDER",
    "TRIGGER;RELATED=START:-PT15M",
    "ACTION:DISPLAY",
    "END:VALARM",
    "END:VEVENT",
    "END:VCALENDAR",
)

VCARD3 = _ics(
    "BEGIN:VCARD",
    "VERSION:3.0",
    "PRODID:-//Apple Inc.//iPhone OS 17.0//EN",
    "N:Müller;Jürgen;;Dr.;",
    "FN:Dr. Jürgen Müller",
    "ORG:Acme\\, Inc.;Sales",
    "TITLE:Head of Sales",
    "item1.EMAIL;type=INTERNET;type=pref:juergen@acme.example",
    "item1.X-ABLabel:_$!<Work>!$_",
    "TEL;type=CELL;type=VOICE;type=pref:+49 170 1234567",
    "ADR;type=WORK:;;Hauptstr. 1;Berlin;;10115;Germany",
    "NOTE:Met at the fair\\nlikes coffee",
    "END:VCARD",
)

VCARD4 = _ics(
    "BEGIN:VCARD",
    "VERSION:4.0",
    "UID:urn:uuid:4fbe8971-0bc3-424c-9c26-36c3e1eff6b1",
    "FN:Jane Doe",
    "N:Doe;Jane;;;",
    "EMAIL;TYPE=work;PREF=1:jane@example.com",
    "EMAIL;TYPE=home:jane.home@example.net",
    'TEL;VALUE=uri;TYPE="voice,cell":tel:+1-555-555-0100',
    "ORG:Example Corp.",
    "END:VCARD",
)


def _event(ical: ModuleType, *props: Any) -> Any:
    return ical.Component(
        "VCALENDAR",
        [ical.Prop("VERSION", {}, "2.0")],
        [ical.Component("VEVENT", list(props), [])],
    )


def _vevent(root: Any) -> Any:
    return next(c for c in root.children if c.name == "VEVENT")


# -- round trip ------------------------------------------------------------


@pytest.mark.parametrize("sample", [NEXTCLOUD, ICLOUD, OUTLOOK, VCARD3, VCARD4])
def test_round_trip_is_byte_identical_but_for_folding(ical: ModuleType, sample: bytes) -> None:
    out = ical.serialize(ical.parse(sample, max_bytes=ical.MAX_BYTES))
    assert _unfold(out) == _unfold(sample)
    for line in out.split(b"\r\n")[:-1]:
        assert len(line) <= 75
    assert out.endswith(b"\r\n")


def test_bare_lf_and_tab_folds_are_read(ical: ModuleType) -> None:
    data = b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:one\n\ttwo\nEND:VEVENT\nEND:VCALENDAR\n"
    root = ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert ical.text_value(_vevent(root).first("SUMMARY")) == "onetwo"
    assert ical.serialize(root) == (
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:onetwo\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def test_an_edit_rewrites_only_the_changed_line(ical: ModuleType) -> None:
    root = ical.parse(NEXTCLOUD, max_bytes=ical.MAX_BYTES)
    event = _vevent(root)
    i = next(n for n, p in enumerate(event.props) if p.name == "SUMMARY")
    event.props[i] = ical.text_prop("SUMMARY", "Neu; geplant")
    attendee = event.first("ATTENDEE")
    attendee.params["PARTSTAT"] = ["ACCEPTED"]
    out = _unfold(ical.serialize(root)).split(b"\r\n")
    before = _unfold(NEXTCLOUD).split(b"\r\n")
    changed = [(a, b) for a, b in zip(before, out, strict=True) if a != b]
    assert changed == [
        (b"SUMMARY:Planung Q1\\, Budget & Ziele", b"SUMMARY:Neu\\; geplant"),
        (
            b"ATTENDEE;CN=Bob Meier;CUTYPE=INDIVIDUAL;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PART"
            b"ICIPANT;RSVP=TRUE;SCHEDULE-STATUS=1.1:mailto:bob@example.org",
            b'ATTENDEE;CN="Bob Meier";CUTYPE=INDIVIDUAL;PARTSTAT=ACCEPTED;ROLE=REQ-PARTI'
            b"CIPANT;RSVP=TRUE;SCHEDULE-STATUS=1.1:mailto:bob@example.org",
        ),
    ]


def test_lookups_ignore_case_and_vcard_groups(ical: ModuleType) -> None:
    card = ical.parse(VCARD3, max_bytes=ical.MAX_BYTES)
    email = card.first("email")
    assert email is not None
    assert email.name == "ITEM1.EMAIL"
    assert email.key == "EMAIL"
    assert email.params == {"TYPE": ["INTERNET", "pref"]}
    assert [p.key for p in card.find("X-ABLABEL")] == ["X-ABLABEL"]
    assert card.first("PHOTO") is None


# -- vCard -----------------------------------------------------------------


def test_vcard_3_fields(ical: ModuleType) -> None:
    card = ical.parse(VCARD3, max_bytes=ical.MAX_BYTES)
    assert card.name == "VCARD"
    assert ical.text_value(card.first("FN")) == "Dr. Jürgen Müller"
    assert card.first("EMAIL").value == "juergen@acme.example"
    assert card.first("TEL").value == "+49 170 1234567"
    assert card.first("TEL").params["TYPE"] == ["CELL", "VOICE", "pref"]
    assert ical.text_parts(card.first("ORG")) == ["Acme, Inc.", "Sales"]
    assert ical.text_parts(card.first("ADR"))[2:5] == ["Hauptstr. 1", "Berlin", ""]
    assert ical.text_value(card.first("NOTE")) == "Met at the fair\nlikes coffee"


def test_vcard_4_fields(ical: ModuleType) -> None:
    card = ical.parse(VCARD4, max_bytes=ical.MAX_BYTES)
    assert ical.text_value(card.first("FN")) == "Jane Doe"
    assert [p.value for p in card.find("EMAIL")] == ["jane@example.com", "jane.home@example.net"]
    tel = card.first("TEL")
    assert tel.value == "tel:+1-555-555-0100"
    assert tel.params == {"VALUE": ["uri"], "TYPE": ["voice,cell"]}
    assert ical.text_parts(card.first("ORG")) == ["Example Corp."]


def test_vcard_21_bare_parameters_survive(ical: ModuleType) -> None:
    data = _ics("BEGIN:VCARD", "VERSION:2.1", "TEL;WORK;VOICE:+1 555", "END:VCARD")
    card = ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert card.first("TEL").params == {"WORK": [], "VOICE": []}
    card.first("TEL").value = "+1 556"
    assert b"TEL;WORK;VOICE:+1 556\r\n" in ical.serialize(card)


# -- writing text safely ---------------------------------------------------

_BREAKS = ["\r\n", "\n", "\r", "\u2028", "\u2029", "\x0b", "\x0c", "\x85"]


@pytest.mark.parametrize("brk", _BREAKS)
def test_text_cannot_add_a_property(ical: ModuleType, brk: str) -> None:
    prop = ical.text_prop("SUMMARY", f"Hi{brk}ATTENDEE:mailto:x@evil{brk}END:VEVENT")
    out = ical.serialize(_event(ical, prop))
    event = _vevent(ical.parse(out, max_bytes=ical.MAX_BYTES))
    assert [p.name for p in event.props] == ["SUMMARY"]
    assert event.children == []
    assert _unfold(out).count(b"\r\n") == 6


def test_text_prop_example_from_the_brief(ical: ModuleType) -> None:
    prop = ical.text_prop("SUMMARY", "Hi\r\nATTENDEE:mailto:x@evil")
    assert prop.value == "Hi\\nATTENDEE:mailto:x@evil"
    out = ical.serialize(_event(ical, prop))
    assert b"SUMMARY:Hi\\nATTENDEE:mailto:x@evil\r\n" in out
    assert out.count(b"ATTENDEE") == 1
    assert ical.text_value(prop) == "Hi\nATTENDEE:mailto:x@evil"


@pytest.mark.parametrize(
    "text",
    [
        "a;b,c\\d",
        "\\n is not a newline",
        "trailing backslash \\",
        "über ☕ 𝄞 漢字",
        ";;;,,,\\\\",
        "",
    ],
)
def test_text_escapes_round_trip(ical: ModuleType, text: str) -> None:
    prop = ical.text_prop("DESCRIPTION", text)
    out = ical.serialize(_event(ical, prop))
    back = _vevent(ical.parse(out, max_bytes=ical.MAX_BYTES)).first("DESCRIPTION")
    assert ical.text_value(back) == text


def test_text_prop_drops_controls(ical: ModuleType) -> None:
    prop = ical.text_prop("SUMMARY", "a\x00b\x1bc\x7fd\te\r\nf")
    assert ical.text_value(prop) == "abcde\nf"


def test_text_prop_parameters(ical: ModuleType) -> None:
    prop = ical.text_prop("SUMMARY", "Hallo", LANGUAGE="de-DE", X_FOO="a:b")
    assert prop.params == {"LANGUAGE": ["de-DE"], "X-FOO": ["a:b"]}
    out = ical.serialize(_event(ical, prop))
    assert b'SUMMARY;LANGUAGE=de-DE;X-FOO="a:b":Hallo\r\n' in out


@pytest.mark.parametrize("bad", ['de"', "de\r\nX:1", "de\x00", "\u2028"])
def test_text_prop_refuses_a_bad_parameter(ical: ModuleType, mailbox: ModuleType, bad: str) -> None:
    with pytest.raises(mailbox.MailError):
        ical.text_prop("SUMMARY", "x", LANGUAGE=bad)


@pytest.mark.parametrize("name", ["SUMMARY:X", "SUM MARY", "", "SUMMARY\r\nX", "A;B"])
def test_text_prop_refuses_a_bad_name(ical: ModuleType, mailbox: ModuleType, name: str) -> None:
    with pytest.raises(mailbox.MailError):
        ical.text_prop(name, "x")


def test_address_prop(ical: ModuleType) -> None:
    prop = ical.address_prop(
        "ATTENDEE", "bob@example.org", "Meier, Bob; Jr: CEO", RSVP="TRUE", PARTSTAT="NEEDS-ACTION"
    )
    assert prop.value == "mailto:bob@example.org"
    out = ical.serialize(_event(ical, prop))
    assert b'ATTENDEE;CN="Meier, Bob; Jr: CEO";RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:b' in _unfold(
        out
    )
    back = _vevent(ical.parse(out, max_bytes=ical.MAX_BYTES)).first("ATTENDEE")
    assert back.params["CN"] == ["Meier, Bob; Jr: CEO"]
    assert back.value == "mailto:bob@example.org"
    plain = ical.address_prop("ORGANIZER", "anna@example.org")
    assert plain.params == {}


@pytest.mark.parametrize(
    "cn", ['Bob "the boss"', "Bob\r\nATTENDEE:mailto:x@evil", "B\x00b", "B\u2028"]
)
def test_address_prop_refuses_a_bad_cn(ical: ModuleType, mailbox: ModuleType, cn: str) -> None:
    with pytest.raises(mailbox.MailError):
        ical.address_prop("ATTENDEE", "bob@example.org", cn)


@pytest.mark.parametrize(
    "addr",
    [
        "",
        "bob",
        "bob@example.org\r\nATTENDEE:mailto:x@evil",
        "a@b.c;RSVP=TRUE",
        'a"@b.c',
        "a@b.c:x",
        "bob@example.org\n",
        "bob@example.org\r",
        "bob@exam\x01ple.org",
        "bob@example.org\u2028",
    ],
)
def test_address_prop_refuses_a_bad_address(
    ical: ModuleType, mailbox: ModuleType, addr: str
) -> None:
    with pytest.raises(mailbox.MailError):
        ical.address_prop("ATTENDEE", addr)


@pytest.mark.parametrize(
    "prop",
    [
        ("SUMMARY", {}, "a\r\nX:1"),
        ("SUMMARY", {}, "a\x00"),
        ("SUMMARY:X", {}, "a"),
        ("SUMMARY", {"CN": ['a"b']}, "a"),
        ("SUMMARY", {"CN": ["a\nb"]}, "a"),
        ("SUMMARY", {"C N": ["a"]}, "a"),
    ],
)
def test_serialize_refuses_what_cannot_be_written(
    ical: ModuleType, mailbox: ModuleType, prop: tuple[str, dict[str, list[str]], str]
) -> None:
    with pytest.raises(mailbox.MailError):
        ical.serialize(_event(ical, ical.Prop(*prop)))


@pytest.mark.parametrize(
    "prop",
    [
        ("SUMMARY", {}, "a\x85b"),
        ("SUMMARY", {}, "a\u2028b"),
        ("SUMMARY", {}, "a\u2029b"),
        ("SUMMARY", {"CN": ["a\x9fb"]}, "a"),
        ("SUMMARY", {"CN": ["a\u2028b"]}, "a"),
    ],
)
def test_serialize_refuses_c1_and_separators_in_new_lines(
    ical: ModuleType, mailbox: ModuleType, prop: tuple[str, dict[str, list[str]], str]
) -> None:
    with pytest.raises(mailbox.MailError):
        ical.serialize(_event(ical, ical.Prop(*prop)))


def test_unchanged_server_lines_with_c1_and_separators_pass(ical: ModuleType) -> None:
    data = _ics(
        "BEGIN:VEVENT",
        'X-ODD;X-P="p\x85\u2029":v\u2028w\x9f',
        "SUMMARY:a\u2028b",
        "END:VEVENT",
    )
    root = ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert ical.serialize(root) == data
    root.props[0].value = "changed"
    with pytest.raises(Exception, match="cannot be written"):
        ical.serialize(root)


def test_serialize_refuses_a_bad_component_name(ical: ModuleType, mailbox: ModuleType) -> None:
    with pytest.raises(mailbox.MailError):
        ical.serialize(ical.Component("VEVENT\r\nX", [], []))


# -- folding ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "a" * 200,
        "ä" * 200,
        "☕" * 200,
        "𝄞" * 200,
        "x" + "𝄞" * 100,
        "xy" + "漢" * 100,
        "é" * 100,
    ],
)
def test_folding_never_splits_utf8(ical: ModuleType, text: str) -> None:
    out = ical.serialize(_event(ical, ical.text_prop("DESCRIPTION", text)))
    for line in out.split(b"\r\n")[:-1]:
        assert len(line) <= 75
        line.decode("utf-8")
    back = _vevent(ical.parse(out, max_bytes=ical.MAX_BYTES)).first("DESCRIPTION")
    assert ical.text_value(back) == text


def test_folding_random(ical: ModuleType) -> None:
    rng = random.Random(9)
    alphabet = 'ab ;,:\\"äö☕𝄞漢\n'
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 400)))
        out = ical.serialize(_event(ical, ical.text_prop("DESCRIPTION", text)))
        for line in out.split(b"\r\n")[:-1]:
            assert len(line) <= 75
            line.decode("utf-8")
        back = _vevent(ical.parse(out, max_bytes=ical.MAX_BYTES))
        assert [p.name for p in back.props] == ["DESCRIPTION"]
        assert ical.text_value(back.props[0]) == text


# -- refusing bad input ----------------------------------------------------


def _nested(depth: int) -> bytes:
    begins = [f"BEGIN:X{i}" for i in range(depth)]
    return _ics(*begins, *[f"END:X{i}" for i in reversed(range(depth))])


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\r\n\r\n",
        b"BEGIN:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nEND:VEVENT\r\n",
        b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\nBEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        b"VERSION:2.0\r\nBEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\nVERSION:2.0\r\n",
        b"END:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nSUMMARY:a\x00b\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nSUMMARY:a\x1bb\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nno colon here\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nSUM MARY:x\r\nEND:VCALENDAR\r\n",
        b'BEGIN:VCALENDAR\r\nSUMMARY;CN="open:x\r\nEND:VCALENDAR\r\n',
        b'BEGIN:VCALENDAR\r\nSUMMARY;CN="a"b:x\r\nEND:VCALENDAR\r\n',
        b"BEGIN:VCALENDAR\r\nSUMMARY;=x:y\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nSUMMARY:\xff\xfe\r\nEND:VCALENDAR\r\n",
        b" folded first\r\nBEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        b"BEGIN:\r\nEND:\r\n",
        b"BEGIN;X=1:VCALENDAR\r\nEND:VCALENDAR\r\n",
        b"\x00",
        _nested(9),
        _ics(*["BEGIN:X"] * 50_000, *["END:X"] * 50_000),
        b"BEGIN:VCALENDAR\r\n" + b"X:1\r\n" * 5_001 + b"END:VCALENDAR\r\n",
    ],
)
def test_bad_input_is_a_mail_error(ical: ModuleType, mailbox: ModuleType, data: bytes) -> None:
    with pytest.raises(mailbox.MailError) as err:
        ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert err.value.__cause__ is None
    assert len(str(err.value)) < 200


def test_limits_just_inside(ical: ModuleType) -> None:
    assert ical.parse(_nested(8), max_bytes=ical.MAX_BYTES).name == "X0"
    data = b"BEGIN:VCALENDAR\r\n" + b"X:1\r\n" * 5_000 + b"END:VCALENDAR\r\n"
    assert len(ical.parse(data, max_bytes=ical.MAX_BYTES).props) == 5_000


def test_size_cap(ical: ModuleType, mailbox: ModuleType) -> None:
    assert ical.MAX_BYTES == MB
    head, tail = b"BEGIN:VCARD\r\nNOTE:", b"\r\nEND:VCARD\r\n"
    fits = head + b"a" * (MB - len(head) - len(tail)) + tail
    assert len(fits) == MB
    ical.parse(fits, max_bytes=ical.MAX_BYTES)
    with pytest.raises(mailbox.MailError, match="1 MB"):
        ical.parse(fits + b"\r\n", max_bytes=ical.MAX_BYTES)
    with pytest.raises(mailbox.MailError):
        ical.parse(VCARD4, max_bytes=50)


def test_unfolding_takes_linear_time(ical: ModuleType) -> None:
    rng = random.Random(1)
    head, tail = b"BEGIN:VCARD\r\nNOTE:", b"\r\nEND:VCARD\r\n"
    pieces, size, chars = [], len(head) + len(tail), 0
    while True:
        piece = b"a\r\n " if rng.random() < 0.5 else b"ab\r\n "
        if size + len(piece) > MB:
            break
        pieces.append(piece)
        size += len(piece)
        chars += len(piece) - 3
    data = head + b"".join(pieces) + tail
    assert len(data) <= MB
    began = time.perf_counter()
    card = ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert time.perf_counter() - began < 2.0  # was ~8 s when unfolding was quadratic
    assert len(card.first("NOTE").value) == chars


def test_a_fold_inside_a_utf8_sequence_parses(ical: ModuleType) -> None:
    data = b"BEGIN:VCARD\r\nFN:Ren\xc3\r\n \xa9 Dupont\r\nEND:VCARD\r\n"
    card = ical.parse(data, max_bytes=ical.MAX_BYTES)
    assert ical.text_value(card.first("FN")) == "Ren\u00e9 Dupont"
    assert _unfold(ical.serialize(card)) == _unfold(data)


def test_a_utf8_bom_is_ignored(ical: ModuleType) -> None:
    card = ical.parse(b"\xef\xbb\xbf" + VCARD4, max_bytes=ical.MAX_BYTES)
    assert card.name == "VCARD"


def test_random_damage_never_escapes_as_anything_but_mail_error(
    ical: ModuleType, mailbox: ModuleType
) -> None:
    rng = random.Random(5545)
    junk = [b"\r\n", b"\n", b" ", b":", b";", b'"', b",", b"=", b"\\", b"BEGIN:", b"END:", b"\x00"]
    for _ in range(1_000):
        data = bytearray(rng.choice([NEXTCLOUD, ICLOUD, OUTLOOK, VCARD3, VCARD4]))
        for _ in range(rng.randint(1, 6)):
            pos = rng.randrange(len(data))
            if rng.random() < 0.5:
                data[pos : pos + rng.randint(1, 5)] = rng.choice(junk)
            else:
                data[pos] = rng.randrange(256)
        try:
            root = ical.parse(bytes(data), max_bytes=ical.MAX_BYTES)
        except mailbox.MailError:
            continue
        out = ical.serialize(root)
        again = ical.parse(out, max_bytes=ical.MAX_BYTES)
        assert ical.serialize(again) == out


# -- times -----------------------------------------------------------------


def _dt(
    ical: ModuleType, line: str, zone: ZoneInfo = BERLIN, notes: list[str] | None = None
) -> Any:
    card = ical.parse(_ics("BEGIN:VEVENT", line, "END:VEVENT"), max_bytes=ical.MAX_BYTES)
    return ical.to_datetime(card.props[0], zone, notes)


def test_tzid_across_a_dst_switch(ical: ModuleType) -> None:
    winter, all_day = _dt(ical, "DTSTART;TZID=Europe/Berlin:20260328T120000")
    summer, _ = _dt(ical, "DTSTART;TZID=Europe/Berlin:20260329T120000")
    assert all_day is False
    assert winter.utcoffset() == timedelta(hours=1)
    assert summer.utcoffset() == timedelta(hours=2)
    assert summer.astimezone(UTC) - winter.astimezone(UTC) == timedelta(hours=23)
    # 02:30 does not exist on the spring day: read with the offset before the gap.
    gap, _ = _dt(ical, "DTSTART;TZID=Europe/Berlin:20260329T023000")
    assert gap.astimezone(UTC) == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    # 02:30 happens twice in autumn: the first one counts.
    twice, _ = _dt(ical, "DTSTART;TZID=Europe/Berlin:20261025T023000")
    assert twice.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    ny, _ = _dt(ical, 'DTSTART;TZID="America/New_York":20261211T100000', zone=ZoneInfo("UTC"))
    assert ny.astimezone(UTC) == datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def test_value_date_is_all_day(ical: ModuleType) -> None:
    assert _dt(ical, "DTSTART;VALUE=DATE:20261224") == (date(2026, 12, 24), True)
    assert _dt(ical, "DTSTART:20261224") == (date(2026, 12, 24), True)


def test_utc_and_floating_times(ical: ModuleType) -> None:
    value, all_day = _dt(ical, "DTSTART:20261210T130000Z")
    assert value == datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
    assert value.utcoffset() == timedelta(0)
    assert all_day is False
    floating, _ = _dt(ical, "DTSTART:20261210T130000")
    assert floating == datetime(2026, 12, 10, 13, 0, tzinfo=BERLIN)


@pytest.mark.parametrize(
    "tzid",
    ["W. Europe Standard Time", "Mars/Olympus", "../../etc/passwd", "/etc/localtime", "x" * 300],
)
def test_unknown_tzid_falls_back_with_a_note(ical: ModuleType, tzid: str) -> None:
    notes: list[str] = []
    value, all_day = _dt(ical, f'DTSTART;TZID="{tzid}":20261214T090000', notes=notes)
    assert value == datetime(2026, 12, 14, 9, 0, tzinfo=BERLIN)
    assert all_day is False
    assert len(notes) == 1
    assert "Europe/Berlin" in notes[0]
    assert tzid not in notes[0]


def test_outlook_event_uses_the_fallback(ical: ModuleType) -> None:
    event = _vevent(ical.parse(OUTLOOK, max_bytes=ical.MAX_BYTES))
    notes: list[str] = []
    start, _ = ical.to_datetime(event.first("DTSTART"), BERLIN, notes)
    assert start == datetime(2026, 12, 14, 9, 0, tzinfo=BERLIN)
    assert notes
    ical.to_datetime(event.first("DTSTART"), BERLIN)  # no list: no note, no error


@pytest.mark.parametrize(
    "line",
    [
        "DTSTART:",
        "DTSTART:tomorrow",
        "DTSTART:20261332T000000Z",
        "DTSTART:20261210T250000Z",
        "DTSTART:20261210T130000+0100",
        "DTSTART;VALUE=DATE:20261210T130000",
        "DTSTART:2026121",
        "DTSTART:20261210,20261211",
        "DTSTART:٢٠٢٦١٢١٠",
    ],
)
def test_bad_times_are_a_mail_error(ical: ModuleType, mailbox: ModuleType, line: str) -> None:
    with pytest.raises(mailbox.MailError):
        _dt(ical, line)


def test_utc_stamp(ical: ModuleType, mailbox: ModuleType) -> None:
    assert ical.utc_stamp(datetime(2026, 7, 1, 12, 0, 5, tzinfo=BERLIN)) == "20260701T100005Z"
    assert ical.utc_stamp(datetime(2026, 12, 1, 0, 0, tzinfo=UTC)) == "20261201T000000Z"
    with pytest.raises(mailbox.MailError):
        ical.utc_stamp(datetime(2026, 12, 1))


def test_fallback_note_names_a_zone_without_a_key(ical: ModuleType) -> None:
    path = next(
        (
            Path(d) / "Europe" / "Berlin"
            for d in zoneinfo.TZPATH
            if (Path(d) / "Europe" / "Berlin").is_file()
        ),
        None,
    )
    if path is None:
        pytest.skip("no system tz database")
    with path.open("rb") as f:
        zone = ZoneInfo.from_file(f)
    assert zone.key is None
    notes: list[str] = []
    _dt(ical, 'DTSTART;TZID="W. Europe Standard Time":20261214T090000', zone=zone, notes=notes)
    assert "None" not in notes[0]
    assert str(zone) in notes[0]
