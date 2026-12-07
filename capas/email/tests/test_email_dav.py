"""The WebDAV client for CalDAV and CardDAV: discovery (RFC 6764, 4791,
6352), where credentials go, XML from servers we do not control, href
scoping and conditional writes.

Fake servers run on `FakeHttps` (conftest); a guard maps every test name to
loopback, so one server answers for several hosts and tells them apart by
the `Host` header. The last tests run discovery and writes against a real
Stalwart (`stalwart_server`, skipped without Docker)."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest

from .conftest import AGENT, Stalwart, send

#: conftest's `FakeHttps` and `WebRequest`.
FakeHttps = Any
WebRequest = Any

PASSWORD = "Dav-s3cret_pw"
BASIC = "Basic " + base64.b64encode(f"alice:{PASSWORD}".encode()).decode()

NAMESPACES = (
    'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
    'xmlns:card="urn:ietf:params:xml:ns:carddav" xmlns:a="http://apple.com/ns/ical/"'
)
CALENDAR = "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
ADDRESSBOOK = "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
COLLECTION = "<d:resourcetype><d:collection/></d:resourcetype>"
WRITE = (
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "<d:privilege><d:write/></d:privilege></d:current-user-privilege-set>"
)
WRITE_CONTENT = (
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "<d:privilege><d:write-content/></d:privilege></d:current-user-privilege-set>"
)
READ_ONLY = (
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "</d:current-user-privilege-set>"
)


def components(*names: str) -> str:
    inner = "".join(f'<c:comp name="{n}"/>' for n in names)
    return f"<c:supported-calendar-component-set>{inner}</c:supported-calendar-component-set>"


def multistatus(*responses: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="utf-8"?><d:multistatus {NAMESPACES}>'
        + "".join(responses)
        + "</d:multistatus>"
    ).encode()


def response(href: str, props: str, missing: str = "") -> str:
    out = (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
    )
    if missing:
        out += (
            f"<d:propstat><d:prop>{missing}</d:prop>"
            "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        )
    return out + "</d:response>"


def principal_of(href: str) -> str:
    return f"<d:current-user-principal><d:href>{href}</d:href></d:current-user-principal>"


def redirect(location: str, status: int = 301) -> Callable[[Any, WebRequest], None]:
    def route(handler: Any, request: WebRequest) -> None:
        handler.reply(status, b"", {"Location": location})

    return route


def authed(
    body: bytes, *, status: int = 207, dav_header: str = "1, 2, 3, calendar-access"
) -> Callable[[Any, WebRequest], None]:
    """A route that answers PROPFIND/REPORT with `body` and OPTIONS with a
    `DAV:` header, both only with alice's credentials."""

    def route(handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
        elif request.method == "OPTIONS":
            handler.reply(200, b"", {"DAV": dav_header})
        else:
            handler.reply(status, body, {"Content-Type": "application/xml; charset=utf-8"})

    return route


def loopback_guard(mailbox: ModuleType, refuse: tuple[str, ...] = ()) -> Any:
    def guard(host: str) -> list[str]:
        if host in refuse:
            raise mailbox.MailError(f"The server {host} is not reachable.", reason="unreachable")
        return ["127.0.0.1"]

    return guard


def client(
    webclient: ModuleType,
    mailbox: ModuleType,
    server: FakeHttps,
    scope: str,
    refuse: tuple[str, ...] = (),
) -> Any:
    return webclient.WebClient(
        auth=("alice", PASSWORD),
        bearer=None,
        ca_certificate=server.ca_pem,
        guard=loopback_guard(mailbox, refuse),
        scope=scope,
    )


def hosts(server: FakeHttps) -> list[str]:
    return [r.headers.get("host", "").split(":")[0] for r in server.requests]


# --- Nextcloud-shaped -----------------------------------------------------------

NC = "/remote.php/dav/"
NC_PRINCIPAL = "/remote.php/dav/principals/users/alice/"
NC_CALENDARS = "/remote.php/dav/calendars/alice/"
NC_CARDS = "/remote.php/dav/addressbooks/users/alice/"


def nextcloud(server: FakeHttps, *, members: tuple[str, ...] | None = None, dav: str = "") -> None:
    server.routes["/.well-known/caldav"] = redirect(NC)
    server.routes["/.well-known/carddav"] = redirect(NC)
    server.routes[NC] = authed(multistatus(response(NC, principal_of(NC_PRINCIPAL) + COLLECTION)))
    server.routes[NC_PRINCIPAL] = authed(
        multistatus(
            response(
                NC_PRINCIPAL,
                f"<c:calendar-home-set><d:href>{NC_CALENDARS}</d:href></c:calendar-home-set>"
                f"<card:addressbook-home-set><d:href>{NC_CARDS}</d:href>"
                "</card:addressbook-home-set>"
                "<c:calendar-user-address-set><d:href>mailto:Alice@Example.TEST</d:href>"
                f"<d:href>{NC_PRINCIPAL}</d:href>"
                "<d:href>MAILTO:alice.smith@example.test</d:href></c:calendar-user-address-set>",
            )
        )
    )
    if members is None:
        members = (
            response(NC_CALENDARS, COLLECTION + "<d:displayname>alice</d:displayname>"),
            response(
                NC_CALENDARS + "personal/",
                CALENDAR
                + "<d:displayname>Personal</d:displayname>"
                + components("VEVENT")
                + WRITE
                + "<a:calendar-color>#0082C9</a:calendar-color>",
            ),
            response(
                NC_CALENDARS + "tasks/",
                CALENDAR + "<d:displayname>Tasks</d:displayname>" + components("VTODO") + READ_ONLY,
            ),
            response(
                NC_CALENDARS + "work",
                CALENDAR + "<d:displayname>Work</d:displayname>" + WRITE_CONTENT,
                missing="<c:supported-calendar-component-set/>",
            ),
            response(
                NC_CALENDARS + "inbox/",
                "<d:resourcetype><d:collection/><c:schedule-inbox/></d:resourcetype>",
            ),
            response("/remote.php/dav/calendars/bob/shared/", CALENDAR + WRITE),
            response(NC_CALENDARS + "personal/nested/", CALENDAR + WRITE),
        )
    server.routes[NC_CALENDARS] = authed(
        multistatus(*members), dav_header=dav or "1, 3, access-control, calendar-access"
    )
    server.routes[NC_CARDS] = authed(
        multistatus(
            response(NC_CARDS, COLLECTION),
            response(
                NC_CARDS + "contacts/",
                ADDRESSBOOK + "<d:displayname>Contacts</d:displayname>" + WRITE,
            ),
        )
    )


def test_nextcloud_calendars_are_found_through_well_known(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server, dav="1, 3, access-control, calendar-access, calendar-auto-schedule")
    base = https_server.url("/")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")

    assert home.principal == https_server.url(NC_PRINCIPAL)
    assert home.home == https_server.url(NC_CALENDARS)
    assert home.addresses == frozenset({"alice@example.test", "alice.smith@example.test"})
    assert home.auto_schedule is True
    found = {c.name: c for c in home.collections}
    # The home itself, the inbox, another user's calendar and a nested one
    # are not calendars of this home.
    assert set(found) == {"Personal", "Tasks", "Work"}
    personal = found["Personal"]
    assert personal.href == https_server.url(NC_CALENDARS + "personal/")
    assert personal.kind == "calendar"
    assert personal.writable is True
    assert personal.components == frozenset({"VEVENT"})
    assert personal.color == "#0082C9"
    assert found["Tasks"].writable is False
    assert found["Tasks"].components == frozenset({"VTODO"})
    # write-content is enough; a calendar without a component set takes all.
    assert found["Work"].writable is True
    assert found["Work"].href == https_server.url(NC_CALENDARS + "work/")
    assert "VEVENT" in found["Work"].components
    # The well-known request goes without credentials; every later one with.
    first = https_server.requests[0]
    assert first.path == "/.well-known/caldav" and "authorization" not in first.headers
    depth = {
        r.path: r.headers.get("depth") for r in https_server.requests if r.method == "PROPFIND"
    }
    assert depth[NC_CALENDARS] == "1" and depth[NC_PRINCIPAL] == "0"


def test_nextcloud_addressbooks_are_found(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    base = https_server.url("/")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "addressbook")
    assert home.home == https_server.url(NC_CARDS)
    assert [(c.name, c.kind, c.writable) for c in home.collections] == [
        ("Contacts", "addressbook", True)
    ]
    assert home.auto_schedule is False


def test_no_auto_schedule_without_it_in_the_dav_header(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    base = https_server.url("/")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")
    assert home.auto_schedule is False
    assert any(r.method == "OPTIONS" and r.path == NC_CALENDARS for r in https_server.requests)


def test_a_url_with_a_path_is_asked_directly(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    url = https_server.url(NC)
    home = dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert {c.name for c in home.collections} == {"Personal", "Tasks", "Work"}
    assert all(r.path != "/.well-known/caldav" for r in https_server.requests)


def test_a_calendar_url_is_the_only_collection(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    personal = NC_CALENDARS + "personal/"
    https_server.routes[personal] = authed(
        multistatus(
            response(
                personal,
                principal_of(NC_PRINCIPAL)
                + CALENDAR
                + "<d:displayname>Personal</d:displayname>"
                + components("VEVENT")
                + WRITE,
            )
        )
    )
    url = https_server.url(personal)
    home = dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert [c.href for c in home.collections] == [url]
    assert home.addresses == frozenset({"alice@example.test", "alice.smith@example.test"})
    # Nothing from the home is listed.
    assert all(r.path != NC_CALENDARS or r.method == "OPTIONS" for r in https_server.requests)


# --- iCloud-shaped: the home is on a sibling host ---------------------------------

ICLOUD_HOME = "/123/calendars/"


def icloud(server: FakeHttps) -> None:
    sibling = server.url(ICLOUD_HOME, host="p52-dav.example.test")
    server.routes["/.well-known/caldav"] = redirect("/")
    server.routes["/"] = authed(multistatus(response("/", principal_of("/123/principal/"))))
    server.routes["/123/principal/"] = authed(
        multistatus(
            response(
                "/123/principal/",
                f"<c:calendar-home-set><d:href>{sibling}</d:href></c:calendar-home-set>"
                "<c:calendar-user-address-set><d:href>mailto:alice@example.test</d:href>"
                "</c:calendar-user-address-set>",
            )
        )
    )
    server.routes[ICLOUD_HOME] = authed(
        multistatus(
            response(ICLOUD_HOME, COLLECTION),
            response(
                ICLOUD_HOME + "home/",
                CALENDAR
                + "<d:displayname>Home</d:displayname>"
                + components("VEVENT", "VTODO")
                + WRITE,
            ),
        ),
        dav_header="1, 2, access-control, calendar-access, calendar-auto-schedule",
    )


def test_icloud_home_on_a_sibling_host_gets_credentials_from_the_authenticated_answer(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    icloud(https_server)
    base = https_server.url("/", host="dav.example.test")
    web = client(webclient, mailbox, https_server, base)
    home = dav.discover(web, base, "calendar")
    sibling = https_server.url(ICLOUD_HOME, host="p52-dav.example.test")
    assert home.home == sibling
    assert [c.href for c in home.collections] == [sibling + "home/"]
    assert home.auto_schedule is True
    listing = [r for r in https_server.requests if r.path == ICLOUD_HOME]
    assert listing and all(r.headers.get("authorization") == BASIC for r in listing)
    assert all(r.headers["host"].startswith("p52-dav.example.test") for r in listing)
    assert web.allows_credentials_for(sibling)


def imap_login(**overrides: str) -> dict[str, str]:
    values = {
        "incoming_protocol": "imap",
        "incoming_host": "imap.mail.me.com",
        "incoming_security": "ssl",
        "incoming_port": "993",
        "smtp_host": "smtp.mail.me.com",
        "smtp_security": "ssl",
        "smtp_port": "465",
        "username": "alice",
        "password": PASSWORD,
        "from_address": "alice@example.test",
    }
    values.update(overrides)
    return values


def icloud_both(server: FakeHttps) -> None:
    """iCloud-shaped: calendars and contacts each on their own partition
    host, named by the principal's authenticated answer."""
    cal_home = server.url(ICLOUD_HOME, host="p52-caldav.icloud.com")
    card_home = server.url("/123/carddavhome/", host="p52-contacts.icloud.com")
    server.routes["/.well-known/caldav"] = redirect("/")
    server.routes["/.well-known/carddav"] = redirect("/")
    server.routes["/"] = authed(multistatus(response("/", principal_of("/123/principal/"))))
    server.routes["/123/principal/"] = authed(
        multistatus(
            response(
                "/123/principal/",
                f"<c:calendar-home-set><d:href>{cal_home}</d:href></c:calendar-home-set>"
                f"<card:addressbook-home-set><d:href>{card_home}</d:href>"
                "</card:addressbook-home-set>",
            )
        )
    )
    server.routes[ICLOUD_HOME] = authed(
        multistatus(
            response(ICLOUD_HOME, COLLECTION),
            response(ICLOUD_HOME + "home/", CALENDAR + components("VEVENT") + WRITE),
        )
    )
    server.routes["/123/carddavhome/"] = authed(
        multistatus(
            response("/123/carddavhome/", COLLECTION),
            response("/123/carddavhome/card/", ADDRESSBOOK),
        )
    )


def test_the_check_label_keeps_both_partition_hosts_whole(
    dav: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    icloud_both(https_server)
    acct = mailbox.Account.from_fields(
        imap_login(
            caldav_url=https_server.url("/", host="caldav.icloud.com"),
            carddav_url=https_server.url("/", host="contacts.icloud.com"),
            ca_certificate=https_server.ca_pem,
        )
    )
    label = dav.check_label("IMAP at imap.mail.me.com", acct, loopback_guard(mailbox))
    assert len(label) <= 80
    assert "CalDAV at p52-caldav.icloud.com" in label
    assert "CardDAV at p52-contacts.icloud.com" in label
    assert label.startswith("IMAP")
    # Credentials went to the partition hosts only after the principal named them.
    homes = [r for r in https_server.requests if r.path in (ICLOUD_HOME, "/123/carddavhome/")]
    assert homes and all(r.headers.get("authorization") == BASIC for r in homes)


def test_a_home_on_another_port_of_the_same_host_names_the_port(
    dav: ModuleType, mailbox: ModuleType, https_server: FakeHttps, web_pki: Any
) -> None:
    from .conftest import FakeHttps as Server

    other = Server(web_pki)
    try:
        home = other.url(ICLOUD_HOME)
        https_server.routes["/dav/"] = authed(multistatus(response("/dav/", principal_of("/p/"))))
        https_server.routes["/p/"] = authed(
            multistatus(
                response(
                    "/p/", f"<c:calendar-home-set><d:href>{home}</d:href></c:calendar-home-set>"
                )
            )
        )
        other.routes[ICLOUD_HOME] = authed(
            multistatus(
                response(ICLOUD_HOME, COLLECTION),
                response(ICLOUD_HOME + "home/", CALENDAR + components("VEVENT") + WRITE),
            )
        )
        acct = mailbox.Account.from_fields(
            imap_login(caldav_url=https_server.url("/dav/"), ca_certificate=https_server.ca_pem)
        )
        assert dav.check(acct, "calendar", loopback_guard(mailbox)) == f"localhost:{other.port}"
    finally:
        other.close()


def test_the_label_fits_long_hosts_and_shortens_the_mail_part(dav: ModuleType) -> None:
    long_host = "a" * 60 + ".example.test"
    label = dav.fit_label(
        "IMAP at " + "m" * 70 + ".example.test",
        [("CalDAV", long_host), ("CardDAV", "p52-contacts.icloud.com")],
        [],
    )
    assert len(label) <= 80
    mail, cal, card = label.split(" · ")
    assert mail.startswith("IMAP") and mail.endswith("…")
    assert cal.startswith("CalDAV at aaaa") and cal.endswith("…") and len(cal) <= 10 + 40
    assert card == "CardDAV at p52-contacts.icloud.com"
    # Short enough: nothing is cut.
    assert (
        dav.fit_label("JMAP at api.example.test", [], ["calendars (JMAP)", "contacts (JMAP)"])
        == "JMAP at api.example.test · calendars (JMAP) · contacts (JMAP)"
    )


def test_a_check_error_names_the_status_but_never_the_servers_text(
    dav: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def not_found(handler: Any, request: WebRequest) -> None:
        handler.reply(404, b"<html>internal-build-1234 at dav-07.corp</html>")

    https_server.routes["/dav/"] = not_found
    acct = mailbox.Account.from_fields(
        imap_login(caldav_url=https_server.url("/dav/"), ca_certificate=https_server.ca_pem)
    )
    with pytest.raises(mailbox.MailError) as caught:
        dav.check(acct, "calendar", loopback_guard(mailbox))
    assert str(caught.value) == (
        "Mail signs in, but calendar: the CalDAV server answered HTTP 404."
    )
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_a_message_starting_with_another_server_is_lower_cased(dav: ModuleType) -> None:
    assert dav.lower_first("Another server is not reachable.") == (
        "another server is not reachable."
    )
    assert dav.lower_first("CalDAV server refused") == "CalDAV server refused"


def test_a_cross_host_well_known_redirect_is_refused_and_named(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    target = https_server.url("/", host="dav.example.test")
    https_server.routes["/.well-known/caldav"] = redirect(target)
    base = https_server.url("/", host="example.test")
    web = client(webclient, mailbox, https_server, base)
    with pytest.raises(mailbox.MailError) as caught:
        dav.discover(web, base, "calendar")
    message = str(caught.value)
    assert target in message and "CalDAV URL" in message
    assert hosts(https_server) == ["example.test"]
    assert all("authorization" not in r.headers for r in https_server.requests)
    assert not web.allows_credentials_for(target)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_well_known_redirect_to_http_is_refused(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/.well-known/carddav"] = redirect(f"http://localhost:{https_server.port}/")
    base = https_server.url("/")
    with pytest.raises(mailbox.MailError, match="https"):
        dav.discover(client(webclient, mailbox, https_server, base), base, "addressbook")
    assert len(https_server.requests) == 1


def test_too_many_well_known_redirects(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    for i in range(10):
        https_server.routes[f"/r{i}"] = redirect(f"/r{i + 1}")
    https_server.routes["/.well-known/caldav"] = redirect("/r0")
    base = https_server.url("/")
    with pytest.raises(mailbox.MailError, match="too many"):
        dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")


# --- hrefs out of bounds -----------------------------------------------------------


def test_a_principal_href_to_http_is_refused(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    plain = f"http://localhost:{https_server.port}{NC_PRINCIPAL}"
    https_server.routes[NC] = authed(multistatus(response(NC, principal_of(plain))))
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="https"):
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert [r.path for r in https_server.requests] == [NC]


@pytest.mark.parametrize(("kind", "name"), [("calendar", "CalDAV"), ("addressbook", "CardDAV")])
def test_a_principal_on_another_origin_is_refused_and_named(
    kind: str,
    name: str,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    nextcloud(https_server)
    elsewhere = https_server.url(NC_PRINCIPAL, host="dav.example.test")
    https_server.routes[NC] = authed(multistatus(response(NC, principal_of(elsewhere))))
    url = https_server.url(NC)
    web = client(webclient, mailbox, https_server, url)
    with pytest.raises(mailbox.MailError) as caught:
        dav.discover(web, url, kind)
    assert str(caught.value) == (
        f"The {name} server names your account at dav.example.test:{https_server.port}. "
        f"If you trust it, enter that address as the {name} URL."
    )
    assert "dav.example.test" not in hosts(https_server)
    assert not web.allows_credentials_for(elsewhere)
    assert caught.value.__context__ is None


def test_a_principal_on_another_port_is_refused(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    https_server.routes[NC] = authed(
        multistatus(response(NC, principal_of(f"https://localhost:1{NC_PRINCIPAL}")))
    )
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="names your account at localhost:1"):
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")


def test_the_home_may_change_origin_once(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    # The iCloud shape: principal on the origin asked, home on a partition.
    icloud(https_server)
    base = https_server.url("/", host="dav.example.test")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")
    assert home.principal == https_server.url("/123/principal/", host="dav.example.test")
    assert home.home == https_server.url(ICLOUD_HOME, host="p52-dav.example.test")


def test_a_principal_href_with_user_info_is_not_called_not_https(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    sneaky = f"https://alice@localhost:{https_server.port}{NC_PRINCIPAL}"
    https_server.routes[NC] = authed(multistatus(response(NC, principal_of(sneaky))))
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError) as caught:
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert "not a valid https address" in str(caught.value)


def test_a_listed_href_with_user_info_is_not_called_not_https(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes[NC] = authed(
        multistatus(response(f"https://x@localhost:{https_server.port}/a/", COLLECTION))
    )
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="not a valid https address"):
        dav.propfind(client(webclient, mailbox, https_server, url), url, b"<x/>", "0")


def test_the_principal_answer_must_describe_the_address_asked(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    # Another resource's principal, listed first, is not ours.
    https_server.routes[NC] = authed(
        multistatus(response(NC + "other/", principal_of("/remote.php/dav/principals/bob/")))
    )
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="does not describe the address"):
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert all("bob" not in r.path for r in https_server.requests)


def test_the_matching_response_is_used_whatever_its_place(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    https_server.routes[NC] = authed(
        multistatus(
            response(NC + "other/", principal_of("/remote.php/dav/principals/bob/")),
            # Without the trailing slash and with an encoded letter: the same.
            response("/remote.php/%64av", principal_of(NC_PRINCIPAL)),
        )
    )
    url = https_server.url(NC)
    home = dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert home.principal == https_server.url(NC_PRINCIPAL)


def test_a_home_redirected_in_scope_lists_only_children_of_the_final_url(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    moved = "/remote.php/dav/calendars/alice-new/"
    nextcloud(https_server)
    https_server.routes[NC_CALENDARS] = redirect(moved)
    https_server.routes[moved] = authed(
        multistatus(
            response(moved, COLLECTION),
            response(moved + "personal/", CALENDAR + WRITE),
            # A child of the home asked for, not of the one that answered.
            response(NC_CALENDARS + "old/", CALENDAR + WRITE),
        )
    )
    base = https_server.url("/")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")
    assert [c.href for c in home.collections] == [https_server.url(moved + "personal/")]
    assert home.home == https_server.url(moved)


def test_a_home_the_guard_refuses_is_not_asked(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    icloud(https_server)
    base = https_server.url("/", host="dav.example.test")
    web = client(webclient, mailbox, https_server, base, refuse=("p52-dav.example.test",))
    with pytest.raises(mailbox.MailError, match="not reachable"):
        dav.discover(web, base, "calendar")
    assert "p52-dav.example.test" not in hosts(https_server)


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.test:{port}/remote.php/dav/calendars/alice/evil/",
        "https://localhost:1/remote.php/dav/calendars/alice/other-port/",
        "http://localhost:{port}/remote.php/dav/calendars/alice/plain/",
    ],
)
def test_a_listed_href_outside_scope_or_not_https_is_refused(
    href: str,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    nextcloud(
        https_server,
        members=(
            response(NC_CALENDARS, COLLECTION),
            response(href.format(port=https_server.port), CALENDAR + WRITE),
        ),
    )
    base = https_server.url("/")
    with pytest.raises(mailbox.MailError):
        dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")
    assert "evil.test" not in hosts(https_server)


@pytest.mark.parametrize(
    "href",
    [
        "../bob/stolen/",
        "/remote.php/dav/calendars/alice/../bob/stolen/",
        "/remote.php/dav/calendars/alice/%2e%2e/bob/stolen/",
        "/remote.php/dav/calendars/alice/x%2fy/",
        "/remote.php/dav/calendars/alice//stolen/",
        "/remote.php/dav/calendars/",
    ],
)
def test_a_listed_href_outside_the_home_is_not_a_collection(
    href: str,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    nextcloud(
        https_server,
        members=(
            response(NC_CALENDARS, COLLECTION),
            response(href, CALENDAR + WRITE),
            response(NC_CALENDARS + "personal/", CALENDAR + WRITE),
        ),
    )
    base = https_server.url("/")
    home = dav.discover(client(webclient, mailbox, https_server, base), base, "calendar")
    assert [c.href for c in home.collections] == [https_server.url(NC_CALENDARS + "personal/")]


def test_no_principal_is_a_clear_error(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes[NC] = authed(multistatus(response(NC, COLLECTION)))
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="principal"):
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")


def test_no_home_is_a_clear_error(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    https_server.routes[NC_PRINCIPAL] = authed(multistatus(response(NC_PRINCIPAL, COLLECTION)))
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="calendar home"):
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")


def test_a_wrong_password_is_auth_without_the_secret(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    url = https_server.url(NC)
    web = webclient.WebClient(
        auth=("alice", "wrong-Pa55"),
        bearer=None,
        ca_certificate=https_server.ca_pem,
        guard=loopback_guard(mailbox),
        scope=url,
    )
    with pytest.raises(mailbox.MailError) as caught:
        dav.discover(web, url, "calendar")
    assert caught.value.reason == "auth"
    assert "wrong-Pa55" not in str(caught.value)


def test_a_server_echoing_the_password_has_it_scrubbed(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes[NC] = authed(f"broken for {PASSWORD}".encode(), status=500)
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError) as caught:
        dav.discover(client(webclient, mailbox, https_server, url), url, "calendar")
    assert PASSWORD not in str(caught.value) and "500" in str(caught.value)
    assert caught.value.__context__ is None


# --- hostile XML -----------------------------------------------------------------

BILLION_LAUGHS = (
    b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
    + b"".join(
        f'<!ENTITY lol{i} "{("&lol" + (str(i - 1) if i > 1 else "") + ";") * 10}">'.encode()
        for i in range(1, 10)
    )
    + b']><d:multistatus xmlns:d="DAV:"><d:response><d:href>&lol9;</d:href>'
    b"</d:response></d:multistatus>"
)
EXTERNAL_ENTITY = (
    b'<?xml version="1.0"?><!DOCTYPE m [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>/x/</d:href><d:propstat><d:prop>'
    b"<d:displayname>&xxe;</d:displayname></d:prop><d:status>HTTP/1.1 200 OK</d:status>"
    b"</d:propstat></d:response></d:multistatus>"
)
EXTERNAL_DTD = (
    b'<?xml version="1.0"?><!DOCTYPE m SYSTEM "https://evil.test/x.dtd">'
    b'<d:multistatus xmlns:d="DAV:"/>'
)
PLAIN_DOCTYPE = b'<?xml version="1.0"?><!DOCTYPE m><d:multistatus xmlns:d="DAV:"/>'


@pytest.mark.parametrize(
    "body",
    [BILLION_LAUGHS, EXTERNAL_ENTITY, EXTERNAL_DTD, PLAIN_DOCTYPE],
    ids=["billion-laughs", "external-entity", "external-dtd", "doctype"],
)
def test_xml_with_a_doctype_or_entities_is_refused(
    body: bytes,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    https_server.routes[NC] = authed(body)
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="refused") as caught:
        dav.propfind(client(webclient, mailbox, https_server, url), url, b"<x/>", "0")
    assert "lol" not in str(caught.value) and "root:" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "evil.test" not in hosts(https_server)


@pytest.mark.parametrize("length", [True, False], ids=["content-length", "close-delimited"])
def test_an_oversized_multistatus_is_refused(
    length: bool,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    big = multistatus(
        response(NC, "<d:displayname>" + "x" * dav.MAX_MULTISTATUS + "</d:displayname>")
    )

    def route(handler: Any, request: WebRequest) -> None:
        send(handler, 207, big, {"Content-Type": "application/xml"}, length=length)

    https_server.routes[NC] = route
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="too large"):
        dav.propfind(client(webclient, mailbox, https_server, url), url, b"<x/>", "0")


def test_too_many_elements_are_refused(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    # Small in bytes (well under the cap), large in elements.
    many = "<d:x/>" * (dav.MAX_XML_ELEMENTS + 1)
    https_server.routes[NC] = authed(multistatus(response(NC, many)))
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="too many elements") as caught:
        dav.propfind(client(webclient, mailbox, https_server, url), url, b"<x/>", "0")
    assert caught.value.__context__ is None


def test_deep_nesting_is_refused_and_a_normal_depth_is_not(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    url = https_server.url(NC)
    web = client(webclient, mailbox, https_server, url)
    # multistatus > response > propstat > prop: 4 levels before the nest.
    deep = "<d:x>" * (dav.MAX_XML_DEPTH - 3) + "</d:x>" * (dav.MAX_XML_DEPTH - 3)
    https_server.routes[NC] = authed(multistatus(response(NC, deep)))
    with pytest.raises(mailbox.MailError, match="nested too deeply"):
        dav.propfind(web, url, b"<x/>", "0")
    fits = "<d:x>" * (dav.MAX_XML_DEPTH - 4) + "</d:x>" * (dav.MAX_XML_DEPTH - 4)
    https_server.routes[NC] = authed(multistatus(response(NC, fits)))
    assert len(dav.propfind(web, url, b"<x/>", "0")) == 1


def test_the_xml_limits(dav: ModuleType) -> None:
    assert dav.MAX_XML_ELEMENTS == 100_000 and dav.MAX_XML_DEPTH == 64


def test_the_size_cap_is_eight_megabytes(dav: ModuleType) -> None:
    assert dav.MAX_MULTISTATUS == 8 * 1024 * 1024


def test_not_xml_and_not_a_multistatus_are_refused(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    url = https_server.url(NC)
    web = client(webclient, mailbox, https_server, url)
    https_server.routes[NC] = authed(b"<d:multistatus xmlns:d='DAV:'><unclosed>")
    with pytest.raises(mailbox.MailError, match="not valid"):
        dav.propfind(web, url, b"<x/>", "0")
    https_server.routes[NC] = authed(b"<html xmlns='DAV:'/>")
    with pytest.raises(mailbox.MailError, match="multistatus"):
        dav.propfind(web, url, b"<x/>", "0")


def test_propfind_and_report_parse_responses(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    body = multistatus(
        response(
            "event%201.ics",
            '<d:getetag>"e1"</d:getetag><c:calendar-data>BEGIN:VCALENDAR</c:calendar-data>',
            missing="<d:displayname/>",
        ),
        "<d:response><d:href>gone.ics</d:href><d:status>HTTP/1.1 404 Not Found</d:status>"
        "</d:response>",
    )
    https_server.routes[NC_CALENDARS + "personal/"] = authed(body)
    url = https_server.url(NC_CALENDARS + "personal/")
    web = client(webclient, mailbox, https_server, url)
    for answers in (
        dav.report(web, url, b"<c:calendar-query/>"),
        dav.propfind(web, url, b"<x/>", "1"),
    ):
        first, gone = answers
        assert first.href == https_server.url(NC_CALENDARS + "personal/event%201.ics")
        assert first.status == 200
        assert first.text("{DAV:}getetag") == '"e1"'
        assert first.text("{urn:ietf:params:xml:ns:caldav}calendar-data") == "BEGIN:VCALENDAR"
        assert first.text("{DAV:}displayname") == ""
        assert gone.status == 404
    methods = [(r.method, r.headers.get("depth")) for r in https_server.requests]
    assert methods == [("REPORT", "1"), ("PROPFIND", "1")]
    assert all(r.headers.get("authorization") == BASIC for r in https_server.requests)


def test_a_failed_propfind_is_an_error(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    url = https_server.url(NC)
    with pytest.raises(mailbox.MailError, match="404"):
        dav.propfind(client(webclient, mailbox, https_server, url), url, b"<x/>", "0")


# --- resolve_member ---------------------------------------------------------------


def a_home(dav: ModuleType) -> Any:
    base = "https://dav.example.test"
    calendar = dav.Collection(
        href=f"{base}/cal/alice/personal/",
        name="Personal",
        kind="calendar",
        writable=True,
        components=frozenset({"VEVENT"}),
    )
    other = dav.Collection(
        href=f"{base}/cal/alice/work/",
        name="Work",
        kind="calendar",
        writable=False,
        components=frozenset({"VEVENT"}),
    )
    return dav.DavHome(
        principal=f"{base}/p/alice/",
        home=f"{base}/cal/alice/",
        addresses=frozenset(),
        auto_schedule=False,
        collections=(calendar, other),
    )


def test_resolve_member_finds_the_collection(dav: ModuleType) -> None:
    home = a_home(dav)
    collection, url = dav.resolve_member(
        home, "https://DAV.example.test:443/cal/alice/work/abc%40x.ics"
    )
    assert collection.name == "Work"
    assert url == "https://dav.example.test/cal/alice/work/abc%40x.ics"


@pytest.mark.parametrize(
    "href",
    [
        "https://dav.example.test/cal/alice/personal/",  # the collection itself
        "https://dav.example.test/cal/alice/personal",
        "https://dav.example.test/cal/alice/personal/sub/x.ics",  # nested
        "https://dav.example.test/cal/alice/personal/sub/",
        "https://dav.example.test/cal/alice/personal/../../bob/personal/x.ics",
        "https://dav.example.test/cal/alice/personal/..%2f..%2fbob%2fx.ics",
        "https://dav.example.test/cal/alice/personal/%2e%2e",
        "https://dav.example.test/cal/alice/personal/x%252f.ics",
        "https://dav.example.test/cal/alice/personal/..;/x.ics",
        "https://dav.example.test/cal/alice/personal/.;/x.ics",
        "https://dav.example.test/cal/alice/personal/..%3b/x.ics",
        "https://dav.example.test/cal/alice/personal/..;",
        "https://dav.example.test/cal/alice/personal/x.ics;jsessionid=1",
        "https://dav.example.test/cal/alice/personal/.hidden.ics",
        "https://dav.example.test/cal/alice/personal%3b/x.ics",
        "https://dav.example.test/cal/alice/personal//x.ics",
        "https://dav.example.test/cal/alice/personal/x.ics?a=b",
        "https://evil.test/cal/alice/personal/x.ics",
        "https://dav.example.test:8443/cal/alice/personal/x.ics",
        "http://dav.example.test/cal/alice/personal/x.ics",
        "/cal/alice/personal/x.ics",
        "https://dav.example.test/cal/alice/x.ics",  # in the home, not a calendar
        "https://dav.example.test/cal/bob/personal/x.ics",
        "",
    ],
)
def test_resolve_member_refuses_anything_not_directly_inside(dav: ModuleType, href: str) -> None:
    with pytest.raises(dav.MailError):
        dav.resolve_member(a_home(dav), href)


# --- put ---------------------------------------------------------------------------

EVENT = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"


def put_route(server: FakeHttps, status: int, etag: str = '"new"') -> None:
    def route(handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
        else:
            handler.reply(status, b"", {"ETag": etag} if etag else {})

    server.routes[NC_CALENDARS + "personal/x.ics"] = route


def test_put_updates_with_if_match(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    put_route(https_server, 204)
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    web = client(webclient, mailbox, https_server, url)
    assert dav.put(web, url, EVENT, etag='"old"', create=False) == '"new"'
    sent = https_server.requests[-1]
    assert sent.method == "PUT" and sent.body == EVENT
    assert sent.headers["if-match"] == '"old"' and "if-none-match" not in sent.headers
    assert sent.headers["content-type"].startswith("text/calendar")


def test_put_creates_with_if_none_match(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    put_route(https_server, 201)
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    web = client(webclient, mailbox, https_server, url)
    assert dav.put(web, url, EVENT, etag=None, create=True) == '"new"'
    sent = https_server.requests[-1]
    assert sent.headers["if-none-match"] == "*" and "if-match" not in sent.headers


def test_put_maps_412_to_changed_meanwhile(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    put_route(https_server, 412)
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    web = client(webclient, mailbox, https_server, url)
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        dav.put(web, url, EVENT, etag='"old"', create=False)


def test_put_without_an_etag_header_returns_empty(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    put_route(https_server, 204, etag="")
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    web = client(webclient, mailbox, https_server, url)
    assert dav.put(web, url, EVENT, etag='"old"', create=False) == ""


@pytest.mark.parametrize("etag", [None, "", '"a"\r\nX-Evil: 1'])
def test_an_update_needs_a_valid_etag(
    etag: str | None,
    dav: ModuleType,
    webclient: ModuleType,
    mailbox: ModuleType,
    https_server: FakeHttps,
) -> None:
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    with pytest.raises(mailbox.MailError):
        dav.put(client(webclient, mailbox, https_server, url), url, EVENT, etag=etag, create=False)
    assert https_server.requests == []


def test_put_refuses_an_url_out_of_scope_and_a_large_body(
    dav: ModuleType, webclient: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    url = https_server.url(NC_CALENDARS + "personal/x.ics")
    web = client(webclient, mailbox, https_server, url)
    with pytest.raises(mailbox.MailError):
        dav.put(web, url.replace("localhost", "evil.test"), EVENT, etag=None, create=True)
    big = EVENT + b"X" * dav.MAX_OBJECT_BYTES
    with pytest.raises(mailbox.MailError, match="too large"):
        dav.put(web, url, big, etag=None, create=True)
    with pytest.raises(mailbox.MailError):
        dav.put(web, url, b"<html/>", etag=None, create=True)
    assert https_server.requests == []


# --- the login --------------------------------------------------------------------


def dav_login(**overrides: str) -> dict[str, str]:
    values = {
        "incoming_protocol": "jmap",
        "jmap_auth": "bearer",
        "username": "alice@example.test",
        "password": "api-token-123",
        "from_address": "alice@example.test",
        "caldav_url": "https://dav.example.test/",
    }
    values.update(overrides)
    return values


def test_a_bearer_login_with_a_dav_url_needs_a_dav_password(mailbox: ModuleType) -> None:
    with pytest.raises(mailbox.MailError, match="Calendar and contacts password"):
        mailbox.Account.from_fields(dav_login())
    with pytest.raises(mailbox.MailError, match="Calendar and contacts password"):
        mailbox.Account.from_fields(
            dav_login(caldav_url="", carddav_url="https://dav.example.test")
        )
    account = mailbox.Account.from_fields(dav_login(dav_password="app-pw"))
    assert account.dav_password == "app-pw"
    # Without a DAV URL the token is never a DAV password.
    assert mailbox.Account.from_fields(dav_login(caldav_url="")).dav_password == ""
    # Basic sign-in still falls back to the mailbox password.
    basic = mailbox.Account.from_fields(dav_login(jmap_auth="basic"))
    assert basic.dav_password == "api-token-123"


def test_the_dav_client_signs_in_with_the_dav_login(
    dav: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    nextcloud(https_server)
    base = https_server.url("/")
    account = mailbox.Account.from_fields(
        dav_login(
            username="mail-user",
            dav_username="alice",
            dav_password=PASSWORD,
            caldav_url=base,
            carddav_url=base,
            ca_certificate=https_server.ca_pem,
        )
    )
    web = dav.client_for(account, "calendar", loopback_guard(mailbox))
    home = dav.discover(web, account.caldav_url, "calendar")
    assert home.collections
    assert BASIC in {r.headers.get("authorization") for r in https_server.requests}
    assert not any(
        (r.headers.get("authorization") or "").startswith("Bearer") for r in https_server.requests
    )
    assert web.allows_credentials_for(base) and not web.allows_credentials_for(
        "https://example.test/"
    )


def test_no_dav_url_is_a_setup_error(dav: ModuleType, mailbox: ModuleType) -> None:
    account = mailbox.Account.from_fields(dav_login(caldav_url="", jmap_auth="basic"))
    with pytest.raises(mailbox.MailError, match="CalDAV URL"):
        dav.client_for(account, "calendar", None)
    with pytest.raises(mailbox.MailError, match="CardDAV URL"):
        dav.client_for(account, "addressbook", None)


# --- a real server -------------------------------------------------------------------


def stalwart_account(mailbox: ModuleType, stalwart: Stalwart) -> Any:
    return mailbox.Account.from_fields(
        stalwart.fields(AGENT, caldav_url=stalwart.base, carddav_url=stalwart.base)
    )


def test_stalwart_calendars_are_discovered_and_written(
    stalwart: Stalwart, dav: ModuleType, mailbox: ModuleType
) -> None:
    account = stalwart_account(mailbox, stalwart)
    web = dav.client_for(account, "calendar", None)
    home = dav.discover(web, account.caldav_url, "calendar")
    assert home.auto_schedule is True
    assert AGENT["address"] in home.addresses
    calendars = [c for c in home.collections if "VEVENT" in c.components]
    assert calendars, home
    calendar = calendars[0]
    assert calendar.writable and calendar.href.startswith(stalwart.base + "/dav/cal/")

    uid = uuid.uuid4().hex
    url = f"{calendar.href}{uid}.ics"
    event = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//oc8//test//EN\r\nBEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTAMP:20261207T100000Z\r\nDTSTART:20261210T100000Z\r\n"
        "DTEND:20261210T110000Z\r\nSUMMARY:DAV test\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()
    assert dav.resolve_member(home, url) == (calendar, url)
    dav.put(dav.client_for(account, "calendar", None), url, event, etag=None, create=True)

    # Read it back with a calendar-query, as the calendar tools will.
    query = (
        b'<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
        b'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/>'
        b'</d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
        b'<c:time-range start="20261210T000000Z" end="20261211T000000Z"/></c:comp-filter>'
        b"</c:comp-filter></c:filter></c:calendar-query>"
    )
    web = dav.client_for(account, "calendar", None)
    found = {r.href: r for r in dav.report(web, calendar.href, query)}
    assert url in found, list(found)
    etag = found[url].text("{DAV:}getetag")
    assert etag and "SUMMARY:DAV test" in found[url].text(
        "{urn:ietf:params:xml:ns:caldav}calendar-data"
    )
    # The same name again, as a create: refused.
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        dav.put(web, url, event, etag=None, create=True)
    changed = event.replace(b"DAV test", b"DAV test 2")
    new_etag = dav.put(web, url, changed, etag=etag, create=False)
    assert new_etag != etag
    # The old version is stale now.
    with pytest.raises(mailbox.MailError, match="changed meanwhile"):
        dav.put(web, url, event, etag=etag, create=False)


def test_stalwart_addressbooks_are_discovered_and_listed(
    stalwart: Stalwart, dav: ModuleType, mailbox: ModuleType
) -> None:
    account = stalwart_account(mailbox, stalwart)
    web = dav.client_for(account, "addressbook", None)
    home = dav.discover(web, account.carddav_url, "addressbook")
    books = [c for c in home.collections if c.kind == "addressbook"]
    assert books, home
    book = books[0]
    assert book.href.startswith(stalwart.base + "/dav/card/")
    uid = uuid.uuid4().hex
    url = f"{book.href}{uid}.vcf"
    card = (
        f"BEGIN:VCARD\r\nVERSION:4.0\r\nUID:{uid}\r\nFN:Dora Dav\r\n"
        "EMAIL:dora@example.test\r\nEND:VCARD\r\n"
    ).encode()
    dav.put(web, url, card, etag=None, create=True)
    listed = {
        r.href
        for r in dav.propfind(
            dav.client_for(account, "addressbook", None),
            book.href,
            b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:getetag/></d:prop>'
            b"</d:propfind>",
            "1",
        )
    }
    assert url in listed
