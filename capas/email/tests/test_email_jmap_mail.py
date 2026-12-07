"""Reading mail over JMAP, against a fake JMAP server: folders, search,
one mail, attachments, and the tools picking JMAP by the login's protocol.
The answers have exactly the shape of the IMAP ones, which a test checks
against GreenMail."""

from __future__ import annotations

import base64
import json
import os
import ssl
from collections.abc import Callable
from types import ModuleType
from typing import Any
from urllib.parse import unquote

import pytest

#: conftest's `FakeHttps` and `WebRequest`.
FakeHttps = Any
WebRequest = Any

PASSWORD = "Sup3r-secret_pw"
BASIC = "Basic " + base64.b64encode(f"agent:{PASSWORD}".encode()).decode()
CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"
MB = 1024 * 1024


class FakeJmap:
    """A JMAP mail server on the fake HTTPS server: a session, an API that
    answers Mailbox/get, Email/query, Email/get and SearchSnippet/get from
    `mailboxes` and `emails` (resolving back-references), and downloads
    from `blobs`. Every method call is kept in `calls`."""

    def __init__(self, server: FakeHttps) -> None:
        self.server = server
        self.base = f"https://localhost:{server.port}"
        self.mailboxes: list[dict[str, Any]] = [
            {"id": "M1", "name": "Inbox", "parentId": None, "role": "inbox"},
            {"id": "M2", "name": "Sent", "parentId": None, "role": "sent"},
            {"id": "M3", "name": "Projects", "parentId": None, "role": None},
            {"id": "M4", "name": "Alpha", "parentId": "M3", "role": None},
            {"id": "M5", "name": "Trash", "parentId": None, "role": "trash"},
        ]
        self.emails: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.snippets: dict[str, str] = {}
        self.downloads: list[str] = []
        session = {
            "capabilities": {
                CORE: {"maxCallsInRequest": 16, "maxObjectsInGet": 500},
                MAIL: {},
                SUBMISSION: {},
            },
            "accounts": {
                "A1": {
                    "name": "agent@example.test",
                    "accountCapabilities": {MAIL: {}, SUBMISSION: {}},
                }
            },
            "primaryAccounts": {MAIL: "A1", SUBMISSION: "A1"},
            "username": "agent",
            "apiUrl": f"{self.base}/jmap/api",
            "downloadUrl": (
                f"{self.base}/jmap/download/{{accountId}}/{{blobId}}/{{name}}?type={{type}}"
            ),
            "uploadUrl": f"{self.base}/jmap/upload/{{accountId}}/",
            "state": "s1",
        }

        def session_route(handler: Any, request: WebRequest) -> None:
            if request.headers.get("authorization") != BASIC:
                handler.reply(401, b"")
            else:
                handler.reply(200, json.dumps(session).encode())

        server.routes["/jmap/session"] = session_route
        server.routes["/jmap/api"] = self._api
        for blob_id in ("B1", "B2", "B3", "BIG", "B%2F1%20x%3F"):
            server.routes[f"/jmap/download/A1/{blob_id}/blob"] = self._download

    def login(self, **overrides: str) -> dict[str, str]:
        values = {
            "incoming_protocol": "jmap",
            "jmap_url": f"{self.base}/jmap/session",
            "username": "agent",
            "password": PASSWORD,
            "from_address": "agent@example.test",
            "ca_certificate": self.server.ca_pem,
        }
        values.update(overrides)
        return values

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def args(self, method: str) -> dict[str, Any]:
        return next(args for name, args in self.calls if name == method)

    # --- the API ---

    def _download(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        blob_id = unquote(request.path.split("/")[4])
        self.downloads.append(blob_id)
        handler.reply(200, self.blobs[blob_id], {"Content-Type": "application/octet-stream"})

    def _api(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        body = json.loads(request.body)
        results: dict[str, dict[str, Any]] = {}
        responses: list[Any] = []
        for method, args, call_id in body["methodCalls"]:
            self.calls.append((method, args))
            args = self._resolve(args, results)
            answer = getattr(self, "_" + method.replace("/", "_"), None)
            if answer is None:
                responses.append(["error", {"type": "unknownMethod"}, call_id])
                continue
            out = answer(args)
            results[call_id] = out
            responses.append([method, out, call_id])
        handler.reply(
            200, json.dumps({"methodResponses": responses, "sessionState": "s1"}).encode()
        )

    @staticmethod
    def _resolve(args: dict[str, Any], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
        out = {}
        for key, value in args.items():
            if key.startswith("#"):
                assert value["path"] == "/ids"
                out[key[1:]] = results[value["resultOf"]]["ids"]
            else:
                out[key] = value
        return out

    def _Mailbox_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args.get("properties")
        items = [{k: v for k, v in m.items() if not props or k in props} for m in self.mailboxes]
        return {"accountId": "A1", "state": "s", "list": items, "notFound": []}

    def _Email_query(self, args: dict[str, Any]) -> dict[str, Any]:
        cond = args["filter"]
        found = [
            e
            for e in self.emails.values()
            if e["mailboxIds"].get(cond["inMailbox"])
            and ("notKeyword" not in cond or not e["keywords"].get(cond["notKeyword"]))
            and ("subject" not in cond or cond["subject"].lower() in e["subject"].lower())
        ]
        found.sort(key=lambda e: e["receivedAt"], reverse=True)
        ids = [e["id"] for e in found][: args.get("limit", 50)]
        return {"accountId": "A1", "ids": ids, "position": 0, "queryState": "q"}

    def _Email_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args.get("properties")
        out, missing = [], []
        for email_id in args["ids"]:
            email = self.emails.get(email_id)
            if email is None:
                missing.append(email_id)
                continue
            item = {
                k: v for k, v in email.items() if k != "bodyValues" and (not props or k in props)
            }
            item["id"] = email_id
            if props and "bodyValues" in props:
                wanted = set()
                if args.get("fetchTextBodyValues"):
                    wanted |= {p["partId"] for p in email.get("textBody", [])}
                if args.get("fetchHTMLBodyValues"):
                    wanted |= {p["partId"] for p in email.get("htmlBody", [])}
                cap = args.get("maxBodyValueBytes") or 0
                item["bodyValues"] = {
                    pid: {
                        "value": value[:cap] if cap else value,
                        "isTruncated": bool(cap and len(value) > cap),
                        "isEncodingProblem": False,
                    }
                    for pid, value in email.get("bodyValues", {}).items()
                    if pid in wanted
                }
            out.append(item)
        return {"accountId": "A1", "state": "s", "list": out, "notFound": missing}

    def _SearchSnippet_get(self, args: dict[str, Any]) -> dict[str, Any]:
        found = [
            {"emailId": i, "subject": None, "preview": self.snippets.get(i)}
            for i in args["emailIds"]
        ]
        return {"accountId": "A1", "list": found, "notFound": []}

    # --- mails ---

    def add(
        self,
        email_id: str,
        *,
        subject: str = "Hello",
        mailbox: str = "M1",
        keywords: tuple[str, ...] = (),
        received: str = "2026-11-20T10:00:00Z",
        text: str | None = "Hi agent,\nplease have a look.\n",
        html: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        values: dict[str, str] = {}
        text_body: list[dict[str, Any]] = []
        html_body: list[dict[str, Any]] = []
        if text is not None:
            values["1"] = text
            text_body.append({"partId": "1", "type": "text/plain", "charset": "utf-8"})
            html_body.append({"partId": "1", "type": "text/plain", "charset": "utf-8"})
        if html is not None:
            values["2"] = html
            part = {"partId": "2", "type": "text/html", "charset": "utf-8"}
            html_body = [part]
            if text is None:
                text_body = [part]
        email = {
            "id": email_id,
            "blobId": f"raw-{email_id}",
            "mailboxIds": {mailbox: True},
            "keywords": {k: True for k in keywords},
            "size": 1234,
            "receivedAt": received,
            "sentAt": "2026-11-20T10:00:00+00:00",
            "messageId": [f"{email_id}@example.test"],
            "inReplyTo": None,
            "from": [{"name": "Alice", "email": "alice@example.com"}],
            "to": [{"name": None, "email": "agent@example.com"}],
            "cc": None,
            "replyTo": None,
            "subject": subject,
            "preview": "Hi agent, please have a look.",
            "textBody": text_body,
            "htmlBody": html_body,
            "bodyValues": values,
            "attachments": attachments or [],
        }
        self.emails[email_id] = email
        return email


@pytest.fixture
def fake(https_server: FakeHttps) -> FakeJmap:
    return FakeJmap(https_server)


@pytest.fixture
def acct(mailbox: ModuleType, fake: FakeJmap) -> Any:
    return mailbox.Account.from_fields(fake.login())


@pytest.fixture
def g() -> Callable[[str], list[str]]:
    """Every name the fake server answers to is on loopback."""
    return lambda host: ["127.0.0.1"]


def pdf_part(blob_id: str = "B1", size: int = 300, name: str | None = "report.pdf") -> dict:
    return {
        "partId": "3",
        "blobId": blob_id,
        "size": size,
        "name": name,
        "type": "application/pdf",
        "charset": None,
        "disposition": "attachment",
    }


# --- folders ----------------------------------------------------------------


def test_folders_are_listed_by_full_path_with_their_roles(
    jmap_mail: ModuleType, acct: Any, g: Any
) -> None:
    folders = jmap_mail.list_folders(acct, guard=g)
    assert folders == [
        {"name": "Inbox", "special_use": []},
        {"name": "Projects", "special_use": []},
        {"name": "Projects/Alpha", "special_use": []},
        {"name": "Sent", "special_use": ["\\Sent"]},
        {"name": "Trash", "special_use": ["\\Trash"]},
    ]


def test_a_cyclic_folder_tree_does_not_hang(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.mailboxes = [
        {"id": "X", "name": "x", "parentId": "Y", "role": None},
        {"id": "Y", "name": "y", "parentId": "X", "role": None},
    ]
    assert [f["name"] for f in jmap_mail.list_folders(acct, guard=g)] == ["x/y", "y/x"]


# --- search -----------------------------------------------------------------


def test_search_filters_become_one_email_query_with_snippets(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", subject="Invoice 7")
    fake.snippets["E1"] = "the <mark>magic</mark> word &amp; more"
    found = jmap_mail.search(
        acct,
        folder="Projects/Alpha",
        sender="alice@example.com",
        to="agent@example.com",
        subject="Invoice",
        text="magic",
        since="2026-11-01",
        before="2026-12-01",
        unread_only=True,
        limit=500,
        guard=g,
    )
    assert found == []  # E1 is in the inbox, not in Projects/Alpha
    query = fake.args("Email/query")
    expected_filter = {
        "inMailbox": "M4",
        "from": "alice@example.com",
        "to": "agent@example.com",
        "subject": "Invoice",
        "text": "magic",
        "after": "2026-11-01T00:00:00Z",
        "before": "2026-12-01T00:00:00Z",
        "notKeyword": "$seen",
    }
    assert query == {
        "accountId": "A1",
        "filter": expected_filter,
        "sort": [{"property": "receivedAt", "isAscending": False}],
        "collapseThreads": False,
        "limit": 100,
    }
    # The query, its Email/get and the snippets in one request, by
    # back-reference.
    assert fake.methods() == ["Mailbox/get", "Email/query", "Email/get", "SearchSnippet/get"]
    ref = {"resultOf": "c0", "name": "Email/query", "path": "/ids"}
    assert fake.args("Email/get")["#ids"] == ref
    assert set(fake.args("Email/get")["properties"]) >= {"keywords", "size", "preview"}
    snippet = fake.args("SearchSnippet/get")
    assert snippet["#emailIds"] == ref and snippet["filter"] == expected_filter

    # In the inbox it is found, with its snippet free of <mark>.
    hits = jmap_mail.search(acct, text="magic", guard=g)
    assert [h["id"] for h in hits] == ["E1"]
    assert hits[0]["snippet"] == "the magic word & more"


def test_without_filters_the_query_names_only_the_folder(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1")
    jmap_mail.search(acct, guard=g)
    assert fake.args("Email/query")["filter"] == {"inMailbox": "M1"}
    assert fake.args("Email/query")["limit"] == 20
    assert "SearchSnippet/get" not in fake.methods()


@pytest.mark.parametrize("folder", ["INBOX", "inbox", "Inbox", "InBoX"])
def test_inbox_in_any_case_is_the_mailbox_with_the_inbox_role(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap, folder: str
) -> None:
    fake.mailboxes[0]["name"] = "Posteingang"
    jmap_mail.search(acct, folder=folder, guard=g)
    assert fake.args("Email/query")["filter"]["inMailbox"] == "M1"


def test_other_folders_are_matched_by_full_path_with_case(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError, match="The folder 'projects/alpha' does not exist"):
        jmap_mail.search(acct, folder="projects/alpha", guard=g)
    with pytest.raises(mailbox.MailError, match="does not exist"):
        jmap_mail.search(acct, folder="Alpha", guard=g)
    assert "Email/query" not in fake.methods()


def test_a_bad_date_is_refused_as_on_imap(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError, match="is not a date; use YYYY-MM-DD"):
        jmap_mail.search(acct, since="yesterday", guard=g)
    assert fake.calls == []


def test_unread_and_answered_come_from_the_keywords(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", subject="new", received="2026-11-20T10:00:00Z")
    fake.add("E2", subject="read", keywords=("$seen",), received="2026-11-21T10:00:00Z")
    fake.add("E3", subject="done", keywords=("$seen", "$answered"), received="2026-11-22T10:00:00Z")
    hits = jmap_mail.search(acct, guard=g)
    assert [(h["subject"], h["unread"], h["answered"]) for h in hits] == [
        ("done", False, True),
        ("read", False, False),
        ("new", True, False),
    ]
    assert [h["subject"] for h in jmap_mail.search(acct, unread_only=True, guard=g)] == ["new"]


def test_a_search_hit_reads_like_an_imap_one(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", subject="Invoice\r\nBcc: x@y")
    (hit,) = jmap_mail.search(acct, guard=g)
    assert hit == {
        "id": "E1",
        "from": "Alice <alice@example.com>",
        "to": "agent@example.com",
        "subject": "Invoice Bcc: x@y",
        "date": "Fri, 20 Nov 2026 10:00:00 +0000",
        "message_id": "<E1@example.test>",
        "unread": True,
        "answered": False,
        "size": 1234,
    }


# --- one mail ---------------------------------------------------------------


def test_get_returns_the_mail_and_its_folder(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", mailbox="M4", attachments=[pdf_part(), pdf_part("B2", 10, None)])
    mail = jmap_mail.get(acct, "E1", guard=g)
    assert mail["folder"] == "Projects/Alpha"
    assert mail["text"] == "Hi agent,\nplease have a look."
    assert mail["unread"] is True
    assert mail["attachments"] == [
        {"id": "1", "name": "report.pdf", "type": "application/pdf", "size": 300},
        {"id": "2", "name": "attachment-2.pdf", "type": "application/pdf", "size": 10},
    ]
    get_args = fake.args("Email/get")
    assert get_args["ids"] == ["E1"]
    assert get_args["fetchTextBodyValues"] and get_args["fetchHTMLBodyValues"]
    assert get_args["maxBodyValueBytes"] == 80_000
    # Reading is not marking read: nothing but reads was asked.
    assert set(fake.methods()) == {"Mailbox/get", "Email/get"}


def test_an_html_only_mail_is_read_as_text(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add(
        "E1",
        text=None,
        html="<html><head><style>p{}</style></head><body><p>Hello <b>there</b></p>"
        "<script>evil()</script><p>Second</p></body></html>",
    )
    mail = jmap_mail.get(acct, "E1", guard=g)
    assert mail["text"] == "Hello there\n\nSecond"


def test_plain_text_wins_over_html(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", text="plain words", html="<p>html words</p>")
    assert jmap_mail.get(acct, "E1", guard=g)["text"] == "plain words"


def test_a_long_body_is_cut_with_the_note(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", text="x" * 30_000)
    mail = jmap_mail.get(acct, "E1", guard=g)
    assert mail["text_truncated"] is True
    assert mail["text"].startswith("x" * 20_000)
    assert mail["text"].endswith("[Text truncated: showing the first 20,000 of 30,000 characters.]")


def test_a_missing_mail_is_a_clear_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any
) -> None:
    with pytest.raises(mailbox.MailError, match="Mail not found"):
        jmap_mail.get(acct, "NOPE", guard=g)


@pytest.mark.parametrize("bad", ["../x", "a" * 300, "a:b", "INBOX:5:7", "", "a b", "é"])
def test_a_malformed_mail_id_is_refused_before_any_request(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap, bad: str
) -> None:
    for read in (
        lambda: jmap_mail.get(acct, bad, guard=g),
        lambda: jmap_mail.get_attachment(acct, bad, "1", guard=g),
    ):
        with pytest.raises(mailbox.MailError, match="is not a valid mail id"):
            read()
    assert fake.server.requests == []


# --- attachments ------------------------------------------------------------


def test_an_attachment_is_downloaded_from_its_blob(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    pdf = b"%PDF-1.4 \x00\x01" * 30
    fake.blobs["B1"] = pdf
    fake.blobs["B2"] = "Grüße, CSV".encode("latin-1")
    csv = {**pdf_part("B2", 10, "data.csv"), "type": "text/csv", "charset": "iso-8859-1"}
    fake.add("E1", attachments=[pdf_part(), csv])
    got = jmap_mail.get_attachment(acct, "E1", "1", guard=g)
    assert got == {
        "id": "E1",
        "attachment_id": "1",
        "name": "report.pdf",
        "type": "application/pdf",
        "size": len(pdf),
        "data": pdf,
    }
    text = jmap_mail.get_attachment(acct, "E1", "2", guard=g)
    assert text["text"] == "Grüße, CSV" and text["text_truncated"] is False
    assert fake.downloads == ["B1", "B2"]


def test_an_attachment_over_25_mb_is_refused_before_download(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.add("E1", attachments=[pdf_part("BIG", 25 * MB + 1)])
    with pytest.raises(mailbox.MailError, match="larger than the 25 MB that can be read"):
        jmap_mail.get_attachment(acct, "E1", "1", guard=g)
    assert fake.downloads == []
    assert not any("/download/" in r.path for r in fake.server.requests)


def test_an_attachment_bigger_than_announced_is_cut_off_while_reading(
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    acct: Any,
    g: Any,
    fake: FakeJmap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jmap_mail, "MAX_ATTACHMENT_BYTES", 100)
    fake.blobs["B1"] = b"x" * 101
    fake.add("E1", attachments=[pdf_part("B1", 50)])
    with pytest.raises(
        mailbox.MailError, match=r"is more than 100 B, larger than the 100 B that can be read"
    ) as raised:
        jmap_mail.get_attachment(acct, "E1", "1", guard=g)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


@pytest.mark.parametrize("bad", ["0", "3", "-1", "x", ""])
def test_an_attachment_id_out_of_range_is_refused(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap, bad: str
) -> None:
    fake.add("E1", attachments=[pdf_part(), pdf_part("B2")])
    with pytest.raises(mailbox.MailError, match=f"no attachment {bad}; it has 2"):
        jmap_mail.get_attachment(acct, "E1", bad, guard=g)
    assert fake.downloads == []


# --- the tools pick JMAP by the login's protocol ----------------------------


@pytest.fixture
def jmap_env(fake: FakeJmap, mailbox: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge's environment for a JMAP login, as core sets it; the
    bridge's own guard lets the fake server's loopback name through."""
    values = fake.login()
    for env_name, field in mailbox.ENV_FIELDS.items():
        if field in values:
            monkeypatch.setenv(env_name, values[field])
        else:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("OC8_MCP_EMAIL_ALLOWED_PRIVATE", "localhost")


async def test_the_tools_read_over_jmap_when_the_login_says_so(
    tools: ModuleType, fake: FakeJmap, jmap_env: None
) -> None:
    fake.add("E1", subject="Invoice 7", attachments=[pdf_part()])
    fake.blobs["B1"] = b"%PDF"
    handlers = tools.CALL_HANDLERS
    assert [f["name"] for f in await handlers["mail_list_folders"]({})][:1] == ["Inbox"]
    hits = await handlers["mail_search"]({"subject": "Invoice"})
    assert [h["id"] for h in hits] == ["E1"]
    mail = await handlers["mail_get"]({"id": "E1"})
    assert mail["subject"] == "Invoice 7"
    found = await handlers["mail_get_attachment"]({"id": "E1", "attachment_id": "1"})
    assert isinstance(found, tools.FileContent)
    assert (found.name, found.mime_type, found.data) == ("report.pdf", "application/pdf", b"%PDF")
    assert found.details == {
        "id": "E1",
        "attachment_id": "1",
        "name": "report.pdf",
        "type": "application/pdf",
        "size": 4,
    }
    assert any(r.path == "/jmap/api" for r in fake.server.requests)


async def test_the_bridge_sends_a_jmap_attachment_as_binary_content(
    bridge: ModuleType, fake: FakeJmap, jmap_env: None
) -> None:
    from mcp import types

    fake.add("E1", attachments=[pdf_part(name="März bericht.pdf")])
    fake.blobs["B1"] = b"%PDF-1.4 \x00\x01"
    result = await bridge._on_call_tool(
        None,
        types.CallToolRequestParams(
            name="mail_get_attachment", arguments={"id": "E1", "attachment_id": "1"}
        ),
    )
    assert not result.is_error
    details, blob = result.content
    assert json.loads(details.text)["name"] == "März bericht.pdf"
    assert isinstance(blob, types.EmbeddedResource)
    assert base64.b64decode(blob.resource.blob) == b"%PDF-1.4 \x00\x01"


async def test_an_imap_id_on_a_jmap_login_is_refused(
    tools: ModuleType, mailbox: ModuleType, fake: FakeJmap, jmap_env: None
) -> None:
    with pytest.raises(mailbox.MailError, match="not a valid mail id"):
        await tools.CALL_HANDLERS["mail_get"]({"id": "INBOX:5:7"})


def test_the_tools_pick_the_module_by_protocol(
    tools: ModuleType, mailbox: ModuleType, jmap_mail: ModuleType, fake: FakeJmap
) -> None:
    jmap_login = mailbox.Account.from_fields(fake.login())
    assert tools._mail(jmap_login) is jmap_mail
    for protocol in ("imap", "pop3"):
        imap_login = mailbox.Account.from_fields(
            {
                "incoming_protocol": protocol,
                "incoming_host": "mail.example.test",
                "incoming_port": "993",
                "incoming_security": "ssl",
                "smtp_host": "mail.example.test",
                "smtp_port": "465",
                "smtp_security": "ssl",
                "username": "agent",
                "password": PASSWORD,
                "from_address": "agent@example.test",
            }
        )
        assert tools._mail(imap_login) is mailbox


def test_both_modules_have_the_same_reading_functions(
    mailbox: ModuleType, jmap_mail: ModuleType
) -> None:
    import inspect

    for name in ("list_folders", "search", "get", "get_attachment"):
        assert inspect.signature(getattr(jmap_mail, name)) == inspect.signature(
            getattr(mailbox, name)
        ), name


# --- the same shapes as IMAP --------------------------------------------------


def _shape(value: Any) -> Any:
    """Keys and value types, recursively."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(v) for v in value[:1]]
    return type(value).__name__


async def test_the_answers_have_the_shape_of_the_imap_ones(
    tools: ModuleType,
    mailbox: ModuleType,
    jmap_mail: ModuleType,
    greenmail: Any,
    mail_env: Callable[..., dict[str, str]],
    make_mail: Any,
    fake: FakeJmap,
    g: Any,
    trust_test_certificates: Callable[..., ssl.SSLContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # GreenMail's trust for IMAP; the login's own CA for the fake JMAP server.
    def context(host: str, ca_certificate: str = "") -> ssl.SSLContext:
        if ca_certificate:
            return ssl.create_default_context(cadata=ca_certificate)
        return trust_test_certificates(host, ca_certificate)

    monkeypatch.setattr(mailbox, "tls_context", context)
    pdf = b"%PDF-1.4 \x00\x01" * 30
    greenmail.append(
        make_mail(
            subject="Invoice 7",
            message_id="<E1@example.test>",
            attachments=[("report.pdf", "application/pdf", pdf), ("a.txt", "text/plain", b"hi")],
        )
    )
    imap_hits = await tools.CALL_HANDLERS["mail_search"]({"text": "look"})
    imap_mail = await tools.CALL_HANDLERS["mail_get"]({"id": imap_hits[0]["id"]})
    imap_folders = await tools.CALL_HANDLERS["mail_list_folders"]({})
    imap_att = mailbox.get_attachment(mailbox.Account.from_env(os.environ), imap_hits[0]["id"], "2")

    txt = {**pdf_part("B2", 2, "a.txt"), "type": "text/plain", "charset": "utf-8"}
    fake.add("E1", subject="Invoice 7", attachments=[pdf_part("B1", len(pdf)), txt])
    fake.blobs["B1"], fake.blobs["B2"] = pdf, b"hi"
    acct = mailbox.Account.from_fields(fake.login())
    fake.snippets["E1"] = "please have a <mark>look</mark>"
    jmap_hits = jmap_mail.search(acct, text="look", guard=g)
    # `snippet` is JMAP's own addition, only with a text filter.
    assert jmap_hits[0].pop("snippet") == "please have a look"
    jmap_got = jmap_mail.get(acct, "E1", guard=g)
    jmap_folders = jmap_mail.list_folders(acct, guard=g)
    jmap_att = jmap_mail.get_attachment(acct, "E1", "2", guard=g)

    assert _shape(jmap_hits[0]) == _shape(imap_hits[0])
    assert _shape(jmap_got) == _shape(imap_mail)
    assert _shape(jmap_folders[0]) == _shape(imap_folders[0])
    assert _shape(jmap_att) == _shape(imap_att)
    # The same mail reads the same, but for its id.
    for key in ("from", "to", "subject", "date", "message_id", "unread", "answered"):
        assert jmap_hits[0][key] == imap_hits[0][key], key
    for key in ("from", "to", "subject", "date", "message_id", "attachments"):
        assert jmap_got[key] == imap_mail[key], key
    # JMAP body values have their CRLF as LF (RFC 8621 §4.1.4).
    assert jmap_got["text"] == imap_mail["text"].replace("\r\n", "\n")
    assert {k: v for k, v in jmap_att.items() if k != "id"} == {
        k: v for k, v in imap_att.items() if k != "id"
    }


def test_a_blob_id_is_percent_encoded_into_the_download_url(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.blobs["B/1 x?"] = b"odd"
    fake.add("E1", attachments=[pdf_part("B/1 x?", 3)])
    assert jmap_mail.get_attachment(acct, "E1", "1", guard=g)["data"] == b"odd"
    (download,) = [r for r in fake.server.requests if "/download/" in r.path]
    assert download.path.startswith("/jmap/download/A1/B%2F1%20x%3F/blob?")


@pytest.mark.parametrize(
    "bad",
    ["text/html\r\nX-Evil: 1", "a pdf file", "application/pdf; name=x", "", None, 7, "/pdf"],
)
def test_an_attachment_type_that_is_not_a_media_type_is_octet_stream(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap, bad: Any
) -> None:
    fake.blobs["B1"] = b"%PDF"
    fake.add("E1", attachments=[{**pdf_part(name="x"), "type": bad}])
    listed = jmap_mail.get(acct, "E1", guard=g)["attachments"]
    assert listed[0]["type"] == "application/octet-stream"
    got = jmap_mail.get_attachment(acct, "E1", "1", guard=g)
    assert got["type"] == "application/octet-stream" and "text" not in got


def test_without_an_inbox_role_a_folder_named_inbox_in_any_case_is_used(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.mailboxes[0]["role"] = None
    fake.mailboxes[0]["name"] = "Inbox"
    jmap_mail.search(acct, folder="INBOX", guard=g)
    assert fake.args("Email/query")["filter"]["inMailbox"] == "M1"
