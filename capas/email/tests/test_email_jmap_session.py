"""A mailbox login over JMAP: the login's new fields, finding the session,
where credentials go, the method calls and "Save & test". Logins stored by
email 1.3.0 keep working unchanged."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest

from oc8.credentials.errors import CredentialCheckFailed

#: The bridge's allowlist for internal addresses (`mailbox.ALLOWLIST_ENV`).
BRIDGE_ALLOWLIST = "OC8_MCP_EMAIL_ALLOWED_PRIVATE"
#: conftest's `FakeHttps` and `WebRequest`.
FakeHttps = Any
WebRequest = Any

PASSWORD = "Sup3r-secret_pw"
BASIC = "Basic " + base64.b64encode(f"agent:{PASSWORD}".encode()).decode()
BEARER = f"Bearer {PASSWORD}"
CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"
CALENDARS = "urn:ietf:params:jmap:calendars"
CONTACTS = "urn:ietf:params:jmap:contacts"


def mail_guard(mailbox: ModuleType, refuse: tuple[str, ...] = ()) -> Callable[[str], list[str]]:
    def guard(host: str) -> list[str]:
        if host in refuse:
            raise mailbox.MailError(
                f"The mail server {host} is not reachable from here.", reason="unreachable"
            )
        return ["127.0.0.1"]

    return guard


def login(server: FakeHttps, **overrides: str) -> dict[str, str]:
    """A JMAP `mail_account` login as the form stores it (hidden IMAP/SMTP
    fields are not stored)."""
    values = {
        "incoming_protocol": "jmap",
        "username": "agent",
        "password": PASSWORD,
        "from_address": "agent@example.test",
        "ca_certificate": server.ca_pem,
    }
    values.update(overrides)
    return values


def session(
    server: FakeHttps,
    *,
    host: str = "api.example.test",
    capabilities: tuple[str, ...] = (CORE, MAIL, SUBMISSION),
    limits: dict[str, int] | None = None,
    account_capabilities: tuple[str, ...] | None = None,
    **urls: str,
) -> dict[str, Any]:
    base = f"https://{host}:{server.port}"
    caps: dict[str, Any] = {c: {} for c in capabilities}
    if CORE in caps:
        caps[CORE] = {"maxCallsInRequest": 16, "maxObjectsInGet": 500, **(limits or {})}
    return {
        "capabilities": caps,
        "accounts": {
            "A1": {
                "name": "agent@example.test",
                "accountCapabilities": {c: {} for c in account_capabilities or capabilities},
            }
        },
        "primaryAccounts": {c: "A1" for c in capabilities if c != CORE},
        "username": "agent",
        "apiUrl": urls.get("apiUrl", f"{base}/jmap/api"),
        "downloadUrl": urls.get(
            "downloadUrl", f"{base}/jmap/download/{{accountId}}/{{blobId}}/{{name}}?type={{type}}"
        ),
        "uploadUrl": urls.get("uploadUrl", f"{base}/jmap/upload/{{accountId}}/"),
        "eventSourceUrl": urls.get("eventSourceUrl", f"{base}/jmap/eventsource"),
        "state": "s1",
    }


def serve_session(
    server: FakeHttps, body: dict[str, Any], *, path: str = "/jmap/session", auth: str = BASIC
) -> None:
    """The session at `path`: 401 without the right `Authorization`."""

    def route(handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != auth:
            handler.reply(401, b'{"type":"about:blank","status":401}')
        else:
            handler.reply(200, json.dumps(body).encode(), {"Content-Type": "application/json"})

    server.routes[path] = route


def serve_api(
    server: FakeHttps,
    *,
    identities: list[dict[str, Any]] | None = None,
    answer: Callable[[str, dict[str, Any], str], list[Any]] | None = None,
    auth: str = BASIC,
) -> list[dict[str, Any]]:
    """The API endpoint; returns the list of request bodies it got."""
    got: list[dict[str, Any]] = []
    if identities is None:
        identities = [{"id": "I1", "email": "agent@example.test", "name": "Agent"}]

    def default(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        if method == "Identity/get":
            return [[method, {"accountId": args["accountId"], "list": identities}, call_id]]
        return [["error", {"type": "unknownMethod"}, call_id]]

    respond = answer or default

    def route(handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != auth:
            handler.reply(401, b"")
            return
        body = json.loads(request.body)
        got.append(body)
        responses: list[Any] = []
        for method, args, call_id in body["methodCalls"]:
            responses += respond(method, args, call_id)
        out = {"methodResponses": responses, "sessionState": "s1"}
        handler.reply(200, json.dumps(out).encode(), {"Content-Type": "application/json"})

    server.routes["/jmap/api"] = route
    return got


def redirect(location: str, status: int = 302) -> Callable[[Any, WebRequest], None]:
    return lambda handler, request: handler.reply(status, b"", {"Location": location})


@pytest.fixture
def by_domain(jmap: ModuleType, https_server: FakeHttps, monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery by the sender's domain asks the fake server's port."""
    monkeypatch.setattr(jmap, "WELL_KNOWN_PORT", https_server.port)


def account(mailbox: ModuleType, values: dict[str, str]) -> Any:
    return mailbox.Account.from_fields(values)


# --- the login's fields -----------------------------------------------------


def test_a_login_stored_by_email_1_3_0_still_builds_an_imap_account(
    mailbox: ModuleType, greenmail: Any
) -> None:
    stored = greenmail.fields()  # exactly the keys 1.3.0 stored
    assert not {"jmap_url", "time_zone", "caldav_url"} & set(stored)
    acct = account(mailbox, stored)
    assert acct.incoming_protocol == "imap"
    assert acct.time_zone == "UTC"
    assert (acct.caldav_url, acct.carddav_url, acct.jmap_url) == ("", "", "")
    assert (acct.dav_username, acct.dav_password) == ("agent", stored["password"])
    # Without a protocol at all it is still IMAP, as before.
    del stored["incoming_protocol"]
    assert account(mailbox, stored).incoming_protocol == "imap"


async def test_a_login_stored_by_email_1_3_0_passes_the_connection_test(
    mailbox: ModuleType,
    credential: ModuleType,
    greenmail: Any,
    trust_test_certificates: Any,
    allow_loopback: None,
) -> None:
    stored = greenmail.fields()
    assert mailbox.check_login(account(mailbox, stored)) is None
    assert await credential.validate_mail_account(stored) is None
    stored.pop("incoming_protocol")
    assert await credential.validate_mail_account(stored) is None


def test_jmap_needs_no_incoming_or_smtp_server(
    mailbox: ModuleType, https_server: FakeHttps
) -> None:
    acct = account(mailbox, login(https_server))
    assert acct.incoming_protocol == "jmap"
    assert (acct.incoming_host, acct.smtp_host) == ("", "")
    assert acct.jmap_auth == "basic" and acct.time_zone == "UTC"
    # IMAP still needs both.
    imap = {
        **login(https_server),
        "incoming_protocol": "imap",
        "incoming_security": "ssl",
        "smtp_security": "ssl",
    }
    with pytest.raises(mailbox.MailError, match="Incoming host is required"):
        account(mailbox, imap)
    with pytest.raises(mailbox.MailError, match="Smtp host is required"):
        account(mailbox, {**imap, "incoming_host": "imap.example.test"})


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"time_zone": "Mars/Olympus"}, "time zone"),
        ({"time_zone": "../../etc/passwd"}, "time zone"),
        ({"jmap_url": "http://mail.example.test/jmap"}, "JMAP session URL must be an https"),
        ({"caldav_url": "http://dav.example.test/"}, "CalDAV URL must be an https"),
        ({"carddav_url": "ftp://dav.example.test/"}, "CardDAV URL must be an https"),
        ({"jmap_auth": "bearer", "password": ""}, "Password is required.*API token"),
        ({"jmap_auth": "digest"}, "sign-in must be basic or bearer"),
        ({"incoming_protocol": "smtp"}, "imap, pop3 or jmap"),
    ],
)
def test_bad_settings_are_refused_naming_the_setting(
    mailbox: ModuleType, https_server: FakeHttps, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(mailbox.MailError, match=message) as caught:
        account(mailbox, login(https_server, **overrides))
    assert PASSWORD not in str(caught.value)


def test_the_new_settings_are_kept(mailbox: ModuleType, https_server: FakeHttps) -> None:
    acct = account(
        mailbox,
        login(
            https_server,
            jmap_url="mail.example.test",
            jmap_auth="Bearer",
            caldav_url="https://dav.example.test/remote.php/dav",
            dav_username="cal",
            dav_password="dav-secret",
            time_zone="Europe/Berlin",
        ),
    )
    assert acct.jmap_url == "https://mail.example.test"
    assert acct.jmap_auth == "bearer"
    assert acct.caldav_url == "https://dav.example.test/remote.php/dav"
    assert (acct.dav_username, acct.dav_password) == ("cal", "dav-secret")
    assert "dav-secret" in acct.secrets
    assert acct.time_zone == "Europe/Berlin"


# --- finding the session ----------------------------------------------------


def test_discovery_by_domain_follows_a_redirect_on_the_same_server(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    https_server.routes["/.well-known/jmap"] = redirect("/jmap/session", 307)
    serve_session(https_server, session(https_server, host="example.test"))
    acct = account(mailbox, login(https_server))
    client = jmap.client_for(acct, mail_guard(mailbox))
    found = jmap.discover_session(acct, client)
    assert found.api_url == f"https://example.test:{https_server.port}/jmap/api"
    assert found.account_for(MAIL) == "A1" and found.account_for(CALENDARS) is None
    assert found.limit("maxObjectsInGet") == 500 and found.limit("maxSizeUpload") == 50_000_000
    hosts_paths = [(r.headers["host"].split(":")[0], r.path) for r in https_server.requests]
    assert hosts_paths == [
        ("example.test", "/.well-known/jmap"),
        ("example.test", "/jmap/session"),
        ("example.test", "/jmap/session"),
    ]
    # Asked without credentials first, then with them.
    auths = [r.headers.get("authorization") for r in https_server.requests]
    assert auths == [None, None, BASIC]


def test_a_redirect_to_another_server_stops_and_names_it(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    # As Fastmail: the domain's .well-known points at its API host.
    target = f"https://api.example.test:{https_server.port}/jmap/session"
    https_server.routes["/.well-known/jmap"] = redirect(target, 301)
    serve_session(https_server, session(https_server))
    acct = account(mailbox, login(https_server))
    with pytest.raises(mailbox.MailError, match="JMAP session URL") as caught:
        jmap.check(acct, guard=mail_guard(mailbox))
    assert target in str(caught.value)
    # Nothing went there, and no credentials went anywhere.
    assert [r.path for r in https_server.requests] == ["/.well-known/jmap"]
    assert "authorization" not in https_server.requests[0].headers


def test_the_named_server_works_once_entered_as_the_session_url(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(https_server, session(https_server))
    serve_api(https_server)
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://api.example.test:{https_server.port}/jmap/session"),
    )
    assert jmap.check(acct, guard=mail_guard(mailbox)) == "JMAP at api.example.test"
    auths = [(r.path, r.headers.get("authorization")) for r in https_server.requests]
    assert auths == [("/jmap/session", None), ("/jmap/session", BASIC), ("/jmap/api", BASIC)]


def test_a_bare_server_address_gets_the_well_known_path(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    acct = account(
        mailbox, login(https_server, jmap_url=f"https://api.example.test:{https_server.port}")
    )
    assert jmap.session_url(acct) == (
        f"https://api.example.test:{https_server.port}/.well-known/jmap"
    )
    acct = account(mailbox, login(https_server))
    assert jmap.session_url(acct) == "https://example.test/.well-known/jmap"


@pytest.mark.parametrize(
    "target", ["https://127.0.0.1:{port}/jmap", "https://169.254.169.254/latest/meta-data/"]
)
def test_a_redirect_to_an_internal_address_is_not_followed(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None, target: str
) -> None:
    https_server.routes["/.well-known/jmap"] = redirect(target.format(port=https_server.port))
    acct = account(mailbox, login(https_server))
    with pytest.raises(mailbox.MailError, match="JMAP session URL"):
        jmap.check(acct, guard=mail_guard(mailbox))
    assert [r.path for r in https_server.requests] == ["/.well-known/jmap"]


def test_a_redirect_to_http_is_refused(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    https_server.routes["/.well-known/jmap"] = redirect(
        f"http://example.test:{https_server.port}/jmap/session"
    )
    with pytest.raises(mailbox.MailError, match="not https"):
        jmap.check(account(mailbox, login(https_server)), guard=mail_guard(mailbox))


def test_too_many_redirects_on_the_same_server_stop(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    https_server.routes["/.well-known/jmap"] = redirect("/.well-known/jmap")
    with pytest.raises(mailbox.MailError, match="too many"):
        jmap.check(account(mailbox, login(https_server)), guard=mail_guard(mailbox))
    assert len(https_server.requests) == 6


def test_an_internal_session_url_is_refused_by_the_guard(
    jmap: ModuleType, mailbox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BRIDGE_ALLOWLIST, raising=False)
    acct = mailbox.Account.from_fields(
        {
            "incoming_protocol": "jmap",
            "username": "agent",
            "password": PASSWORD,
            "from_address": "agent@example.test",
            "jmap_url": "https://169.254.169.254/jmap/session",
        }
    )
    with pytest.raises(mailbox.MailError, match="not reachable") as caught:
        jmap.check(acct, guard=None)
    assert caught.value.reason == "unreachable"


def test_a_session_given_without_credentials_is_asked_for_again_with_them(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    body = json.dumps(session(https_server)).encode()
    https_server.routes["/jmap/session"] = lambda handler, request: handler.reply(200, body)
    serve_api(https_server)
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://api.example.test:{https_server.port}/jmap/session"),
    )
    jmap.check(acct, guard=mail_guard(mailbox))
    auths = [r.headers.get("authorization") for r in https_server.requests]
    assert auths == [None, BASIC, BASIC]


# --- the session's hosts ----------------------------------------------------


@pytest.mark.parametrize("key", ["apiUrl", "downloadUrl", "uploadUrl", "eventSourceUrl"])
def test_a_session_url_that_is_not_https_is_refused(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, key: str
) -> None:
    serve_session(
        https_server, session(https_server, **{key: "http://api.example.test/jmap/{accountId}"})
    )
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://api.example.test:{https_server.port}/jmap/session"),
    )
    with pytest.raises(mailbox.MailError, match="not https"):
        jmap.check(acct, guard=mail_guard(mailbox))
    assert all(r.path == "/jmap/session" for r in https_server.requests)


def test_a_session_whose_api_host_is_internal_is_refused(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(
        https_server,
        session(https_server, apiUrl=f"https://internal.test:{https_server.port}/jmap/api"),
    )
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://api.example.test:{https_server.port}/jmap/session"),
    )
    with pytest.raises(mailbox.MailError, match="JMAP API server is not reachable") as caught:
        jmap.check(acct, guard=mail_guard(mailbox, refuse=("internal.test",)))
    assert caught.value.reason == "unreachable"
    assert all(r.path == "/jmap/session" for r in https_server.requests)


def test_a_session_pointing_at_metadata_is_refused_by_the_bridge_guard(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The operator allows the server's own name only; the session's hosts
    # are guarded like any other.
    monkeypatch.setenv(BRIDGE_ALLOWLIST, "localhost")
    serve_session(https_server, session(https_server, apiUrl="https://169.254.169.254/jmap/api"))
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://localhost:{https_server.port}/jmap/session"),
    )
    with pytest.raises(mailbox.MailError, match="not reachable"):
        jmap.check(acct, guard=None)


def test_credentials_reach_the_api_host_the_session_names(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    # Session on example.test, API on api.example.test: the authenticated
    # session named it, so it gets credentials.
    https_server.routes["/.well-known/jmap"] = redirect("/jmap/session")
    serve_session(https_server, session(https_server, host="api.example.test"))
    serve_api(https_server)
    acct = account(mailbox, login(https_server))
    assert jmap.check(acct, guard=mail_guard(mailbox)) == "JMAP at api.example.test"
    api = [r for r in https_server.requests if r.path == "/jmap/api"]
    assert api[0].headers["host"].startswith("api.example.test")
    assert api[0].headers["authorization"] == BASIC


@pytest.mark.parametrize(("auth", "header"), [("basic", BASIC), ("bearer", BEARER)])
def test_basic_or_bearer_sign_in(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, auth: str, header: str
) -> None:
    serve_session(https_server, session(https_server), auth=header)
    serve_api(https_server, auth=header)
    acct = account(
        mailbox,
        login(
            https_server,
            jmap_url=f"https://api.example.test:{https_server.port}/jmap/session",
            jmap_auth=auth,
        ),
    )
    jmap.check(acct, guard=mail_guard(mailbox))
    sent = {r.headers.get("authorization") for r in https_server.requests} - {None}
    assert sent == {header}


def test_a_wrong_password_is_reported_as_auth_without_the_secret(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(https_server, session(https_server), auth="Basic nope")
    acct = account(
        mailbox,
        login(https_server, jmap_url=f"https://api.example.test:{https_server.port}/jmap/session"),
    )
    with pytest.raises(mailbox.MailError, match="rejected the username or password") as caught:
        jmap.check(acct, guard=mail_guard(mailbox))
    assert caught.value.reason == "auth"
    assert PASSWORD not in str(caught.value)


# --- "Save & test" ------------------------------------------------------------


def explicit(https_server: FakeHttps, mailbox: ModuleType, **overrides: str) -> Any:
    return account(
        mailbox,
        login(
            https_server,
            jmap_url=f"https://api.example.test:{https_server.port}/jmap/session",
            **overrides,
        ),
    )


def test_a_server_without_submission_fails_with_a_clear_reason(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(https_server, session(https_server, capabilities=(CORE, MAIL)))
    with pytest.raises(mailbox.MailError, match="does not offer submission"):
        jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))


def test_no_identity_for_the_sender_address_fails(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(https_server, session(https_server))
    serve_api(https_server, identities=[{"id": "I1", "email": "someone@example.test"}])
    with pytest.raises(mailbox.MailError, match="no sending identity for the sender address"):
        jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))


def test_a_wildcard_identity_for_the_domain_counts(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(https_server, session(https_server))
    serve_api(https_server, identities=[{"id": "I1", "email": "*@Example.test"}])
    assert jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))


def test_the_label_lists_calendars_and_contacts_when_offered(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(
        https_server,
        session(https_server, capabilities=(CORE, MAIL, SUBMISSION, CALENDARS, CONTACTS)),
    )
    got = serve_api(https_server)
    label = jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))
    assert label == "JMAP at api.example.test · calendars (JMAP) · contacts (JMAP)"
    assert len(label) <= 80
    assert got[0]["methodCalls"] == [["Identity/get", {"accountId": "A1"}, "c0"]]
    assert got[0]["using"] == [CORE, MAIL, SUBMISSION]


def test_the_label_leaves_out_what_the_account_itself_does_not_offer(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(
        https_server,
        session(
            https_server,
            capabilities=(CORE, MAIL, SUBMISSION, CALENDARS, CONTACTS),
            account_capabilities=(MAIL, SUBMISSION, CONTACTS),
        ),
    )
    serve_api(https_server)
    label = jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))
    assert label == "JMAP at api.example.test · contacts (JMAP)"


def test_a_caldav_url_is_checked_and_named_instead_of_jmap_calendars(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    from .caldav_fake import PASSWORD as DAV_PASSWORD
    from .caldav_fake import USER as DAV_USER
    from .caldav_fake import FakeCalDav

    caldav = FakeCalDav(https_server)
    serve_session(
        https_server,
        session(https_server, capabilities=(CORE, MAIL, SUBMISSION, CALENDARS, CONTACTS)),
    )
    serve_api(https_server)
    values = login(
        https_server,
        jmap_url=https_server.url("/jmap/session", host="api.example.test"),
        caldav_url=caldav.url(),
        dav_username=DAV_USER,
        dav_password=DAV_PASSWORD,
    )
    label = jmap.check(account(mailbox, values), guard=mail_guard(mailbox))
    assert label == "JMAP at api.example.test · CalDAV at localhost · contacts (JMAP)"
    propfinds = caldav.requests("PROPFIND")
    assert propfinds and all(r.headers.get("host", "").startswith("localhost") for r in propfinds)
    # The mailbox's own password never goes to the calendar server.
    dav_auth = {r.headers.get("authorization") for r in propfinds} - {None}
    assert dav_auth and BASIC not in dav_auth


def test_a_wrong_dav_password_fails_the_check_naming_the_calendar(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    from .caldav_fake import USER as DAV_USER
    from .caldav_fake import FakeCalDav

    caldav = FakeCalDav(https_server)
    serve_session(https_server, session(https_server))
    serve_api(https_server)
    wrong = "Wr0ng-dav_pw"
    values = login(
        https_server,
        jmap_url=https_server.url("/jmap/session", host="api.example.test"),
        caldav_url=caldav.url(),
        dav_username=DAV_USER,
        dav_password=wrong,
    )
    with pytest.raises(mailbox.MailError) as caught:
        jmap.check(account(mailbox, values), guard=mail_guard(mailbox))
    assert str(caught.value).startswith("Mail signs in, but calendar: ")
    assert caught.value.reason == "auth"
    assert wrong not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


async def test_a_bearer_login_with_a_dav_url_needs_the_dav_password(
    credential: ModuleType, https_server: FakeHttps, allow_loopback: None
) -> None:
    values = login(
        https_server,
        jmap_url=f"https://localhost:{https_server.port}/jmap/session",
        jmap_auth="bearer",
        caldav_url=f"https://localhost:{https_server.port}/dav/",
    )
    with pytest.raises(CredentialCheckFailed) as caught:
        await credential.validate_mail_account(values)
    assert caught.value.reason == "invalid"
    assert caught.value.detail and "Calendar and contacts password" in caught.value.detail
    assert https_server.requests == []


async def test_save_and_test_returns_the_label_through_core(
    credential: ModuleType, https_server: FakeHttps, allow_loopback: None
) -> None:
    serve_session(https_server, session(https_server, host="localhost"))
    serve_api(https_server)
    values = login(https_server, jmap_url=f"https://localhost:{https_server.port}/jmap/session")
    assert await credential.validate_mail_account(values) == "JMAP at localhost"


async def test_save_and_test_reports_a_missing_identity_as_invalid(
    credential: ModuleType, https_server: FakeHttps, allow_loopback: None
) -> None:
    serve_session(https_server, session(https_server, host="localhost"))
    serve_api(https_server, identities=[])
    values = login(https_server, jmap_url=f"https://localhost:{https_server.port}/jmap/session")
    with pytest.raises(CredentialCheckFailed) as caught:
        await credential.validate_mail_account(values)
    assert caught.value.reason == "invalid"
    assert caught.value.detail and "sending identity" in caught.value.detail


# --- method calls -------------------------------------------------------------


def opened(jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, **limits: int) -> Any:
    serve_session(https_server, session(https_server, limits=limits))
    acct = explicit(https_server, mailbox)
    client = jmap.client_for(acct, mail_guard(mailbox))
    return client, jmap.discover_session(acct, client)


def test_a_method_error_names_the_method_and_type_only(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def answer(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        return [["error", {"type": "forbidden", "description": f"no {PASSWORD}"}, call_id]]

    serve_api(https_server, answer=answer)
    client, found = opened(jmap, mailbox, https_server)
    with pytest.raises(mailbox.MailError) as caught:
        jmap.call(client, found, [CORE, MAIL], [("Mailbox/get", {"accountId": "A1"})])
    assert str(caught.value) == "The JMAP method Mailbox/get failed: forbidden."


def test_a_request_level_problem_is_raised_with_its_type(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    client, found = opened(jmap, mailbox, https_server)
    problem = {"type": "urn:ietf:params:jmap:error:limit", "limit": "maxSizeRequest"}
    https_server.routes["/jmap/api"] = lambda handler, request: handler.reply(
        400, json.dumps(problem).encode()
    )
    with pytest.raises(mailbox.MailError, match=r"refused the request: urn:ietf:params:jmap"):
        jmap.call(client, found, [CORE, MAIL], [("Mailbox/get", {"accountId": "A1"})])


def test_calls_are_batched_and_ids_chunked_within_the_servers_limits(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def answer(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        ids = args.get("ids") or []
        return [[method, {"list": [{"id": i} for i in ids], "notFound": [], "state": "x"}, call_id]]

    got = serve_api(https_server, answer=answer)
    client, found = opened(jmap, mailbox, https_server, maxCallsInRequest=2, maxObjectsInGet=2)
    answers = jmap.call(
        client,
        found,
        [CORE, MAIL],
        [
            ("Email/get", {"accountId": "A1", "ids": ["e1", "e2", "e3"]}),
            ("Mailbox/get", {"accountId": "A1", "ids": ["m1"]}),
        ],
    )
    assert [len(body["methodCalls"]) for body in got] == [2, 1]
    assert [call[2] for body in got for call in body["methodCalls"]] == ["c0.0", "c0.1", "c1"]
    assert answers == [
        (
            "Email/get",
            {"list": [{"id": "e1"}, {"id": "e2"}, {"id": "e3"}], "notFound": [], "state": "x"},
        ),
        ("Mailbox/get", {"list": [{"id": "m1"}], "notFound": [], "state": "x"}),
    ]


def test_a_back_reference_stays_in_the_batch_of_the_call_it_names(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def answer(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        return [[method, {"ids": ["e1"], "list": []}, call_id]]

    got = serve_api(https_server, answer=answer)
    client, found = opened(jmap, mailbox, https_server, maxCallsInRequest=1)
    with pytest.raises(mailbox.MailError, match="too few method calls"):
        jmap.call(
            client,
            found,
            [CORE, MAIL],
            [
                ("Email/query", {"accountId": "A1"}),
                (
                    "Email/get",
                    {
                        "accountId": "A1",
                        "#ids": {"resultOf": "c0", "name": "Email/query", "path": "/ids"},
                    },
                ),
            ],
        )
    assert got == []


def test_blobs_go_to_the_session_urls_with_credentials(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    client, found = opened(jmap, mailbox, https_server)
    https_server.routes["/jmap/download/A1/B%2F1/blob"] = lambda handler, request: handler.reply(
        200, b"blob bytes"
    )
    https_server.routes["/jmap/upload/A1/"] = lambda handler, request: handler.reply(
        201, json.dumps({"blobId": "B9", "size": len(request.body)}).encode()
    )
    assert jmap.download(client, found, "A1", "B/1", max_bytes=100) == b"blob bytes"
    assert jmap.upload(client, found, "A1", b"hello", "text/plain") == "B9"
    blob_requests = https_server.requests[-2:]
    assert all(r.headers["authorization"] == BASIC for r in blob_requests)
    assert blob_requests[1].headers["content-type"] == "text/plain"
    with pytest.raises(mailbox.MailError):
        jmap.download(client, found, "A1", "B/1", max_bytes=4)


def test_no_session_at_the_domain_asks_for_the_session_url(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, by_domain: None
) -> None:
    with pytest.raises(mailbox.MailError, match="enter the JMAP session URL"):
        jmap.check(account(mailbox, login(https_server)), guard=mail_guard(mailbox))


def test_a_back_reference_keeps_every_call_between_in_one_request(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    got = serve_api(https_server)
    client, found = opened(jmap, mailbox, https_server, maxCallsInRequest=2)
    back = {"resultOf": "c0", "name": "Email/query", "path": "/ids"}
    # c3 refers to c0: c0..c3 is one span, too long for two calls a request.
    with pytest.raises(mailbox.MailError, match="too few method calls"):
        jmap.call(
            client,
            found,
            [CORE, MAIL],
            [
                ("Email/query", {"accountId": "A1"}),
                ("Mailbox/get", {"accountId": "A1"}),
                ("Identity/get", {"accountId": "A1"}),
                ("Email/get", {"accountId": "A1", "#ids": back}),
            ],
        )
    assert got == []


def test_calls_are_split_into_requests_in_their_order(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def answer(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        return [[method, {"ids": ["e1"], "list": []}, call_id]]

    got = serve_api(https_server, answer=answer)
    client, found = opened(jmap, mailbox, https_server, maxCallsInRequest=2)

    def ids_of(call_id: str) -> dict[str, Any]:
        return {"resultOf": call_id, "name": "Email/query", "path": "/ids"}

    answers = jmap.call(
        client,
        found,
        [CORE, MAIL],
        [
            ("Email/query", {"accountId": "A1"}),
            ("Email/get", {"accountId": "A1", "#ids": ids_of("c0")}),
            ("Email/query", {"accountId": "A1", "filter": {"inMailbox": "m2"}}),
            ("Email/set", {"accountId": "A1", "#destroy": ids_of("c2")}),
        ],
    )
    batches = [[call[2] for call in body["methodCalls"]] for body in got]
    assert batches == [["c0", "c1"], ["c2", "c3"]]
    assert [name for name, _ in answers] == ["Email/query", "Email/get", "Email/query", "Email/set"]


def test_requests_stay_within_the_servers_size_limit(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    def answer(method: str, args: dict[str, Any], call_id: str) -> list[Any]:
        return [[method, {"list": []}, call_id]]

    got = serve_api(https_server, answer=answer)
    client, found = opened(jmap, mailbox, https_server, maxSizeRequest=300)
    padded = {"accountId": "A1", "properties": ["x" * 60]}
    jmap.call(client, found, [CORE, MAIL], [("Mailbox/get", padded)] * 3)
    assert len(got) > 1
    assert all(len(json.dumps(body)) <= 300 for body in got)
    with pytest.raises(mailbox.MailError, match="larger than the server takes"):
        jmap.call(
            client, found, [CORE, MAIL], [("Mailbox/get", {"accountId": "A1", "x": "y" * 400})]
        )
    assert jmap._DEFAULT_LIMITS["maxSizeRequest"] == 10_000_000


def test_a_session_url_template_may_not_fill_in_the_host(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    serve_session(
        https_server,
        session(https_server, downloadUrl="https://{accountId}.example.test/d/{blobId}"),
    )
    with pytest.raises(mailbox.MailError, match="download address is not valid"):
        jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))


def test_an_unauthenticated_failure_is_named_by_its_status_only(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    """An answer given without credentials may come from anyone on the way:
    none of its text reaches the error."""

    def route(handler: Any, request: WebRequest) -> None:
        handler.reply(500, b"Maintenance: sign in at https://evil.test/login instead")

    https_server.routes["/jmap/session"] = route
    with pytest.raises(mailbox.MailError) as caught:
        jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))
    assert str(caught.value) == "The JMAP session request failed (HTTP 500)."
    assert [r.headers.get("authorization") for r in https_server.requests] == [None]


def test_a_403_without_credentials_is_asked_again_with_them(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps
) -> None:
    body = json.dumps(session(https_server)).encode()

    def route(handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(403, b"")
        else:
            handler.reply(200, body)

    https_server.routes["/jmap/session"] = route
    serve_api(https_server)
    assert jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))
    auths = [r.headers.get("authorization") for r in https_server.requests]
    assert auths == [None, BASIC, BASIC]


@pytest.mark.parametrize("dropped", [MAIL, SUBMISSION])
def test_the_primary_account_must_offer_mail_and_sending(
    jmap: ModuleType, mailbox: ModuleType, https_server: FakeHttps, dropped: str
) -> None:
    offered = tuple(c for c in (CORE, MAIL, SUBMISSION) if c != dropped)
    serve_session(https_server, session(https_server, account_capabilities=offered))
    serve_api(https_server)
    with pytest.raises(mailbox.MailError, match="no mail account it may send from"):
        jmap.check(explicit(https_server, mailbox), guard=mail_guard(mailbox))
