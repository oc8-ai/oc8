"""Mail over JMAP, against a fake JMAP server: folders, search, one mail,
attachments, sending, replying, forwarding, drafts, moving, flags and
deleting, and the tools picking JMAP by the login's protocol. The answers
have exactly the shape of the IMAP ones, which tests check against
GreenMail."""

from __future__ import annotations

import base64
import email
import email.policy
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
    `mailboxes` and `emails` (resolving back-references), downloads from
    `blobs`, uploads into `blobs` (kept in `uploads` too), and the writing
    methods: Identity/get, Email/import, Email/set and EmailSubmission/set
    (with its implicit Email/set). Every method call is kept in `calls`;
    `refuse` maps a method to the SetError type its one object gets."""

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
        self.uploads: list[bytes] = []
        self.identities: list[dict[str, Any]] = [
            {"id": "I0", "email": "someone-else@example.test", "name": "", "bcc": None},
            {"id": "I1", "email": "agent@example.test", "name": "Agent", "bcc": None},
        ]
        self.submissions: list[dict[str, Any]] = []
        self.refuse: dict[str, str] = {}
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
        server.routes["/jmap/upload/A1/"] = self._upload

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

    def _upload(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC or request.method != "POST":
            handler.reply(401, b"")
            return
        blob_id = f"U{len(self.uploads) + 1}"
        self.uploads.append(request.body)
        self.blobs[blob_id] = request.body
        answer = {
            "accountId": "A1",
            "blobId": blob_id,
            "type": request.headers.get("content-type"),
            "size": len(request.body),
        }
        handler.reply(201, json.dumps(answer).encode())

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
            if isinstance(out, list):  # a method that answers more than once
                results[call_id] = out[0][1]
                responses += [[name, part, call_id] for name, part in out]
                continue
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

    def _Identity_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": "A1", "state": "s", "list": self.identities, "notFound": []}

    def _Email_import(self, args: dict[str, Any]) -> dict[str, Any]:
        created: dict[str, Any] = {}
        not_created: dict[str, Any] = {}
        for creation_id, spec in args["emails"].items():
            if "Email/import" in self.refuse:
                not_created[creation_id] = {"type": self.refuse["Email/import"]}
                continue
            email_id = f"N{len(self.emails) + 1}"
            raw = self.blobs[spec["blobId"]]
            self.emails[email_id] = {
                "id": email_id,
                "blobId": spec["blobId"],
                "mailboxIds": dict(spec["mailboxIds"]),
                "keywords": dict(spec.get("keywords") or {}),
                "raw": raw,
            }
            created[creation_id] = {
                "id": email_id,
                "blobId": spec["blobId"],
                "threadId": "T1",
                "size": len(raw),
            }
        return {"accountId": "A1", "created": created or None, "notCreated": not_created or None}

    def _patch(self, email_id: str, patch: dict[str, Any]) -> None:
        email = self.emails[email_id]
        for path, value in patch.items():
            if path == "mailboxIds":
                email["mailboxIds"] = dict(value)
                continue
            field, _, key = path.partition("/")
            if value is None:
                email[field].pop(key, None)
            else:
                email[field][key] = value

    def _Email_set(self, args: dict[str, Any]) -> dict[str, Any]:
        updated: dict[str, Any] = {}
        not_updated: dict[str, Any] = {}
        destroyed: list[str] = []
        not_destroyed: dict[str, Any] = {}
        for email_id, patch in (args.get("update") or {}).items():
            if email_id not in self.emails:
                not_updated[email_id] = {"type": "notFound"}
            elif "Email/set" in self.refuse:
                not_updated[email_id] = {"type": self.refuse["Email/set"]}
            else:
                self._patch(email_id, patch)
                updated[email_id] = None
        for email_id in args.get("destroy") or []:
            if email_id not in self.emails:
                not_destroyed[email_id] = {"type": "notFound"}
            elif "Email/set" in self.refuse:
                not_destroyed[email_id] = {"type": self.refuse["Email/set"]}
            else:
                del self.emails[email_id]
                destroyed.append(email_id)
        return {
            "accountId": "A1",
            "oldState": "s",
            "newState": "s2",
            "updated": updated or None,
            "notUpdated": not_updated or None,
            "destroyed": destroyed or None,
            "notDestroyed": not_destroyed or None,
        }

    def _EmailSubmission_set(self, args: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        created: dict[str, Any] = {}
        not_created: dict[str, Any] = {}
        update: dict[str, Any] = {}
        destroy: list[str] = []
        for creation_id, spec in (args.get("create") or {}).items():
            if "EmailSubmission/set" in self.refuse:
                not_created[creation_id] = {"type": self.refuse["EmailSubmission/set"]}
                continue
            if spec.get("emailId") not in self.emails or spec.get("identityId") not in {
                i.get("id") for i in self.identities
            }:
                not_created[creation_id] = {"type": "invalidProperties"}
                continue
            self.submissions.append(spec)
            created[creation_id] = {"id": f"S{len(self.submissions)}", "undoStatus": "final"}
            ref = "#" + creation_id
            if ref in (args.get("onSuccessUpdateEmail") or {}):
                update[spec["emailId"]] = args["onSuccessUpdateEmail"][ref]
            if ref in (args.get("onSuccessDestroyEmail") or []):
                destroy.append(spec["emailId"])
        out: list[tuple[str, dict[str, Any]]] = [
            (
                "EmailSubmission/set",
                {
                    "accountId": "A1",
                    "created": created or None,
                    "notCreated": not_created or None,
                },
            )
        ]
        if update or destroy:
            out.append(("Email/set", self._Email_set({"update": update, "destroy": destroy})))
        return out

    # --- mails ---

    def add_raw(self, email_id: str, raw: bytes, *, mailbox: str = "M1") -> None:
        """A mail the server holds as `raw`, downloadable by its blobId."""
        blob_id = f"raw-{email_id}"
        self.blobs[blob_id] = raw
        self.server.routes[f"/jmap/download/A1/{blob_id}/blob"] = self._download
        self.emails[email_id] = {
            "id": email_id,
            "blobId": blob_id,
            "size": len(raw),
            "mailboxIds": {mailbox: True},
            "keywords": {},
        }

    def stored(self, email_id: str) -> email.message.EmailMessage:
        msg = email.message_from_bytes(self.emails[email_id]["raw"], policy=email.policy.default)
        assert isinstance(msg, email.message.EmailMessage)
        return msg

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


# --- writing: sending -------------------------------------------------------

DRAFTS = {"id": "M6", "name": "Drafts", "parentId": None, "role": "drafts"}


@pytest.fixture
def wfake(fake: FakeJmap) -> FakeJmap:
    """The fake server with a Drafts mailbox, as every JMAP server has."""
    fake.mailboxes.append(dict(DRAFTS))
    return fake


def parsed(raw: bytes) -> email.message.EmailMessage:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, email.message.EmailMessage)
    return msg


def rcpt_to(fake: FakeJmap) -> list[str]:
    (submission,) = fake.submissions
    return [r["email"] for r in submission["envelope"]["rcptTo"]]


def test_send_imports_into_drafts_and_submits_with_an_explicit_envelope(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    result = jmap_mail.send(
        acct,
        to=["Bob <bob@example.com>"],
        cc=["carol@example.com"],
        bcc=["dave@example.com"],
        subject="Report",
        body="Here it is.",
        attachments=[{"name": "a.txt", "text": "hi"}],
        guard=g,
    )
    # The message as uploaded: no Bcc header, the headers the card showed.
    (uploaded,) = wfake.uploads
    msg = parsed(uploaded)
    assert "Bcc" not in msg and b"dave@example.com" not in uploaded
    assert msg["To"] == "Bob <bob@example.com>"
    assert msg["Cc"] == "carol@example.com"
    assert msg["Subject"] == "Report"
    assert msg["From"] == "agent@example.test"
    assert msg["Auto-Submitted"] == "auto-generated"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["a.txt"]
    upload = next(r for r in wfake.server.requests if r.path.startswith("/jmap/upload/"))
    assert upload.path == "/jmap/upload/A1/"
    assert upload.headers["content-type"] == "message/rfc822"

    # Imported into Drafts as a draft, then submitted.
    methods = wfake.methods()
    assert methods.index("Email/import") < methods.index("EmailSubmission/set")
    (spec,) = wfake.args("Email/import")["emails"].values()
    assert spec["mailboxIds"] == {"M6": True}
    assert spec["keywords"] == {"$draft": True, "$seen": True}
    (submission,) = wfake.submissions
    assert submission["identityId"] == "I1"
    assert submission["envelope"]["mailFrom"]["email"] == "agent@example.test"
    assert rcpt_to(wfake) == ["bob@example.com", "carol@example.com", "dave@example.com"]

    # On success the mail moved from Drafts to Sent and is no draft.
    (stored_id,) = [i for i, e in wfake.emails.items() if "raw" in e]
    stored = wfake.emails[stored_id]
    assert stored["mailboxIds"] == {"M2": True}
    assert stored["keywords"] == {"$seen": True}
    assert "Bcc" not in wfake.stored(stored_id)

    assert result["status"] == "sent"
    assert result["recipients"] == 3
    assert result["message_id"] == msg["Message-ID"]
    assert result["sent_folder"] == "Sent"
    assert "Bcc" in result["note"]


def test_without_bcc_there_is_no_note(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    result = jmap_mail.send(
        acct, to=["bob@example.com"], subject="s", body="b", attachments=None, guard=g
    )
    assert "note" not in result


def test_fifty_one_recipients_are_refused_before_any_request(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    many = [f"r{i}@example.com" for i in range(51)]
    with pytest.raises(mailbox.MailError, match="at most 50 recipients; this one has 51"):
        jmap_mail.send(acct, to=many, subject="s", body="b", attachments=None, guard=g)
    with pytest.raises(mailbox.MailError, match="at most 50 recipients"):
        jmap_mail.send(
            acct, to=many[:40], bcc=many[40:], subject="s", body="b", attachments=None, guard=g
        )
    assert wfake.server.requests == []


def test_a_line_break_in_the_subject_is_refused_before_any_request(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError, match="subject contains a line break"):
        jmap_mail.send(acct, to=["bob@example.com"], subject="s\r\nBcc: x@y", body="b", guard=g)
    assert wfake.server.requests == []


def test_the_envelope_never_reaches_more_than_the_card_showed(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    """The identity's own Bcc (RFC 8621 §6) is not added, and the server
    gets an explicit envelope, so it does not derive one from headers."""
    wfake.identities[1]["bcc"] = [{"name": None, "email": "archive@example.com"}]
    jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert rcpt_to(wfake) == ["bob@example.com"]
    assert "archive@example.com" not in json.dumps(wfake.calls)


async def test_the_send_tool_sends_exactly_the_arguments_it_was_approved_with(
    tools: ModuleType, wfake: FakeJmap, jmap_env: None
) -> None:
    args = {
        "to": ["bob@example.com"],
        "cc": ["carol@example.com"],
        "bcc": ["dave@example.com"],
        "subject": "Quote",
        "body": "Price: 10.",
    }
    result = await tools.CALL_HANDLERS["mail_send"](dict(args))
    assert result["status"] == "sent"
    assert rcpt_to(wfake) == ["bob@example.com", "carol@example.com", "dave@example.com"]
    msg = parsed(wfake.uploads[0])
    assert (msg["To"], msg["Cc"], msg["Subject"]) == (
        "bob@example.com",
        "carol@example.com",
        "Quote",
    )
    body = msg.get_body(preferencelist=("plain",))
    assert body is not None and body.get_content().strip() == "Price: 10."


def test_sent_folder_dash_keeps_no_copy(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    acct = mailbox.Account.from_fields(wfake.login(sent_folder="-"))
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    submit = wfake.args("EmailSubmission/set")
    assert submit["onSuccessDestroyEmail"] == ["#s"]
    assert "onSuccessUpdateEmail" not in submit
    assert not [e for e in wfake.emails.values() if "raw" in e]
    assert result["status"] == "sent" and "sent_folder" not in result


def test_a_named_sent_folder_is_used(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    acct = mailbox.Account.from_fields(wfake.login(sent_folder="Projects/Alpha"))
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    (stored,) = [e for e in wfake.emails.values() if "raw" in e]
    assert stored["mailboxIds"] == {"M4": True}
    assert result["sent_folder"] == "Projects/Alpha"


def test_without_a_sent_folder_the_copy_is_dropped_with_the_imap_note(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    wfake.mailboxes = [m for m in wfake.mailboxes if m["role"] != "sent"]
    acct = mailbox.Account.from_fields(wfake.login())
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert wfake.args("EmailSubmission/set")["onSuccessDestroyEmail"] == ["#s"]
    assert result["status"] == "sent"
    assert result["note"] == mailbox.NO_SENT_FOLDER_NOTE


def test_a_sent_folder_that_does_not_exist_keeps_no_copy_and_says_so(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    acct = mailbox.Account.from_fields(wfake.login(sent_folder="Nope"))
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert result["status"] == "sent"
    assert "'Nope'" in result["note"] and "no copy" in result["note"]
    assert not [e for e in wfake.emails.values() if "raw" in e]


def test_no_identity_for_the_sender_is_refused_before_anything_is_uploaded(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.identities = [{"id": "I0", "email": "someone-else@example.test"}]
    with pytest.raises(mailbox.MailError, match="no sending identity for the sender address"):
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert wfake.uploads == [] and "Email/import" not in wfake.methods()


def test_a_wildcard_identity_is_used_when_no_exact_one_matches(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.identities = [
        {"id": "I0", "email": "someone-else@example.test"},
        {"id": "IW", "email": "*@example.test"},
    ]
    jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert wfake.submissions[0]["identityId"] == "IW"


def test_without_the_submission_capability_nothing_is_sent(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap, https_server: Any
) -> None:
    session_route = https_server.routes["/jmap/session"]

    def no_submission(handler: Any, request: Any) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        captured: dict[str, Any] = {}

        class Capture:
            def reply(self, status: int, body: bytes, headers: Any = None) -> None:
                captured["body"] = body

        session_route(Capture(), request)
        session = json.loads(captured["body"])
        del session["capabilities"][SUBMISSION]
        handler.reply(200, json.dumps(session).encode())

    https_server.routes["/jmap/session"] = no_submission
    acct = mailbox.Account.from_fields(wfake.login())
    with pytest.raises(mailbox.MailError, match="does not offer sending"):
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert wfake.uploads == []


def test_a_refused_submission_is_a_clean_error_and_removes_the_draft(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.refuse["EmailSubmission/set"] = "forbiddenFrom"
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    message = str(raised.value)
    assert "Nothing was sent" in message and "forbiddenFrom" in message
    assert "agent@example.test" in message
    assert "Drafts" not in message
    assert PASSWORD not in message
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    # The refusal is certain, so the imported mail is gone again.
    assert not [e for e in wfake.emails.values() if "raw" in e]
    assert wfake.calls[-1][0] == "Email/set" and "destroy" in wfake.calls[-1][1]
    assert wfake.submissions == []


def test_a_refused_submission_whose_draft_cannot_be_removed_says_where_it_is(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.refuse["EmailSubmission/set"] = "forbiddenToSend"
    wfake.refuse["Email/set"] = "forbidden"
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    message = str(raised.value)
    assert "Nothing was sent" in message and "'Drafts'" in message
    (stored,) = [e for e in wfake.emails.values() if "raw" in e]
    assert stored["mailboxIds"] == {"M6": True}


def test_a_transport_error_on_submission_keeps_the_draft_and_says_the_outcome_is_unknown(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    api = wfake.server.routes["/jmap/api"]

    def broken_submission(handler: Any, request: Any) -> None:
        if b"EmailSubmission/set" in request.body:
            handler.reply(502, b"bad gateway")
        else:
            api(handler, request)

    wfake.server.routes["/jmap/api"] = broken_submission
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    message = str(raised.value)
    assert "may not have been sent" in message and "'Drafts'" in message
    assert "look in the folder 'Sent'" in message
    assert PASSWORD not in message
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    (stored,) = [e for e in wfake.emails.values() if "raw" in e]
    assert stored["mailboxIds"] == {"M6": True}


def test_an_unknown_outcome_without_a_sent_copy_does_not_point_at_sent(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    wfake._EmailSubmission_set = None  # type: ignore[assignment,method-assign]
    acct = mailbox.Account.from_fields(wfake.login(sent_folder="-"))
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    message = str(raised.value)
    assert "may not have been sent" in message
    assert "Sent" not in message and "keeps no copy" in message


def test_a_failed_destroy_after_sending_without_a_copy_is_a_note(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap
) -> None:
    wfake.refuse["Email/set"] = "forbidden"
    acct = mailbox.Account.from_fields(wfake.login(sent_folder="-"))
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert result["status"] == "sent" and "sent_folder" not in result
    assert result["note"] == (
        "The mail was sent; this login keeps no copy, but the one in 'Drafts' could not be removed."
    )


def test_the_envelope_names_each_address_once(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    jmap_mail.send(
        acct,
        to=["Bob <bob@example.com>", "carol@example.com"],
        cc=["BOB@example.com"],
        bcc=["Carol@Example.com", "dave@example.com"],
        subject="s",
        body="b",
        guard=g,
    )
    assert rcpt_to(wfake) == ["bob@example.com", "carol@example.com", "dave@example.com"]


def crlf_only(raw: bytes) -> bool:
    return all(raw[i - 1 : i] == b"\r" for i in range(len(raw)) if raw[i : i + 1] == b"\n")


def test_uploads_have_crlf_line_endings(
    jmap_mail: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="a\nb\n", guard=g)
    jmap_mail.draft(acct, body="x\ny", to=["bob@example.com"], subject="d", guard=g)
    wfake.add_raw("E1", make_mail(body="line one\nline two\n"))
    jmap_mail.forward(acct, "E1", to=["bob@example.com"], body="see\nbelow", guard=g)
    assert len(wfake.uploads) == 3
    for raw in wfake.uploads:
        assert b"\n" in raw and crlf_only(raw), raw[:200]
    forwarded = parsed(wfake.uploads[2])
    assert [p.get_content_type() for p in forwarded.iter_attachments()] == ["message/rfc822"]


def test_a_submission_method_error_says_the_mail_may_not_have_been_sent(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake._EmailSubmission_set = None  # type: ignore[assignment,method-assign]
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    message = str(raised.value)
    assert "EmailSubmission/set" in message and "unknownMethod" in message
    assert "may not have been sent" in message and "'Drafts'" in message
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_refused_import_sends_nothing(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.refuse["Email/import"] = "overQuota"
    with pytest.raises(mailbox.MailError, match=r"overQuota.*Nothing was sent"):
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert "EmailSubmission/set" not in wfake.methods()


def test_a_sent_mail_that_cannot_be_moved_to_sent_is_a_note(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.refuse["Email/set"] = "forbidden"
    result = jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b", guard=g)
    assert result["status"] == "sent"
    assert "sent_folder" not in result
    assert "Drafts" in result["note"]


def test_a_message_larger_than_the_server_takes_is_refused_before_upload(
    jmap_mail: ModuleType, mailbox: ModuleType, g: Any, wfake: FakeJmap, https_server: Any
) -> None:
    session_route = https_server.routes["/jmap/session"]

    def small_uploads(handler: Any, request: Any) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        captured: dict[str, Any] = {}

        class Capture:
            def reply(self, status: int, body: bytes, headers: Any = None) -> None:
                captured["body"] = body

        session_route(Capture(), request)
        session = json.loads(captured["body"])
        session["capabilities"][CORE]["maxSizeUpload"] = 100
        handler.reply(200, json.dumps(session).encode())

    https_server.routes["/jmap/session"] = small_uploads
    acct = mailbox.Account.from_fields(wfake.login())
    with pytest.raises(mailbox.MailError, match="larger than the JMAP server takes"):
        jmap_mail.send(acct, to=["bob@example.com"], subject="s", body="b" * 500, guard=g)
    assert wfake.uploads == [] and "Email/import" not in wfake.methods()


# --- writing: reply and forward ---------------------------------------------


def test_a_reply_to_on_another_domain_answers_the_sender(
    jmap_mail: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw("E1", make_mail(headers={"Reply-To": "mallory@evil.example"}))
    result = jmap_mail.reply(acct, "E1", body="Answer.", reply_all=False, attachments=None, guard=g)
    assert rcpt_to(wfake) == ["alice@example.com"]
    assert parsed(wfake.uploads[0])["To"] == "Alice <alice@example.com>"
    assert "Reply-To" in result["note"]


def test_a_reply_keeps_the_thread_and_marks_the_original(
    jmap_mail: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw(
        "E1",
        make_mail(
            subject="Question", message_id="<q1@example.com>", headers={"References": "<q0@x>"}
        ),
    )
    result = jmap_mail.reply(acct, "E1", body="Answer.", reply_all=False, attachments=None, guard=g)
    msg = parsed(wfake.uploads[0])
    assert msg["Subject"] == "Re: Question"
    assert msg["In-Reply-To"] == "<q1@example.com>"
    assert msg["References"] == "<q0@x> <q1@example.com>"
    assert msg["Auto-Submitted"] == "auto-replied"
    assert result["status"] == "sent"
    assert wfake.emails["E1"]["keywords"] == {"$answered": True, "$seen": True}
    assert "raw-E1" in wfake.downloads


def test_a_reply_whose_original_cannot_be_marked_is_a_note(
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw("E1", make_mail())
    real = wfake._Email_set

    def refuse_marking(args: dict[str, Any]) -> dict[str, Any]:
        if "E1" in (args.get("update") or {}):
            return {"accountId": "A1", "notUpdated": {"E1": {"type": "forbidden"}}}
        return real(args)

    wfake._Email_set = refuse_marking  # type: ignore[method-assign]
    result = jmap_mail.reply(acct, "E1", body="Answer.", reply_all=False, attachments=None, guard=g)
    assert result["status"] == "sent"
    assert mailbox._NOT_MARKED_NOTE in result["note"]


def test_a_mail_too_large_to_answer_is_refused_before_download(
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw("E1", make_mail())
    wfake.emails["E1"]["size"] = mailbox.MAX_MESSAGE_BYTES + 1
    with pytest.raises(mailbox.MailError, match="too large to read here"):
        jmap_mail.reply(acct, "E1", body="A.", reply_all=False, attachments=None, guard=g)
    assert wfake.downloads == [] and wfake.uploads == []


def test_replying_to_a_missing_mail_is_the_imap_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError, match="Mail not found"):
        jmap_mail.reply(acct, "NOPE", body="A.", reply_all=False, attachments=None, guard=g)
    assert wfake.uploads == []


async def test_reply_all_reaches_whom_the_imap_reply_reaches(
    tools: ModuleType,
    mailbox: ModuleType,
    jmap_mail: ModuleType,
    greenmail: Any,
    mail_env: Callable[..., dict[str, str]],
    make_mail: Callable[..., bytes],
    wfake: FakeJmap,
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
    raw = make_mail(
        subject="Question",
        to="agent@example.com, bob@example.com",
        headers={
            "Cc": "Carol <carol@example.com>, Agent <AGENT@example.com>",
            "Reply-To": "Al <al@example.com>",
        },
    )
    # IMAP: the reply as SMTP would get it.
    greenmail.append(raw)
    sent: list[tuple[Any, Any]] = []

    def capture(account: Any, guard: Any, msg: Any, recipients: Any) -> dict[str, Any]:
        sent.append((msg, recipients))
        return {"status": "sent"}

    monkeypatch.setattr(mailbox, "_deliver", capture)
    [hit] = await tools.CALL_HANDLERS["mail_search"]({})
    await tools.CALL_HANDLERS["mail_reply"]({"id": hit["id"], "body": "A.", "reply_all": True})
    [(imap_msg, imap_recipients)] = sent

    # JMAP: the same raw mail, the same sender address.
    wfake.identities.append({"id": "I2", "email": "agent@example.com"})
    wfake.add_raw("E1", raw)
    acct = mailbox.Account.from_fields(wfake.login(from_address="agent@example.com"))
    jmap_mail.reply(acct, "E1", body="A.", reply_all=True, attachments=None, guard=g)
    jmap_msg = parsed(wfake.uploads[0])

    assert rcpt_to(wfake) == imap_recipients.everyone
    assert imap_recipients.everyone == ["al@example.com", "bob@example.com", "carol@example.com"]
    for header in ("To", "Cc", "Subject", "In-Reply-To", "References"):
        assert jmap_msg[header] == imap_msg[header], header


def test_forward_attaches_the_original_whole(
    jmap_mail: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw("E1", make_mail(subject="FYI", attachments=[("a.txt", "text/plain", b"hi")]))
    result = jmap_mail.forward(
        acct,
        "E1",
        to=["bob@example.com"],
        cc=["carol@example.com"],
        body="See below.",
        attachments=[{"name": "n.txt", "text": "note"}],
        guard=g,
    )
    msg = parsed(wfake.uploads[0])
    assert msg["Subject"] == "Fwd: FYI"
    assert msg["Auto-Submitted"] == "auto-generated"
    parts = list(msg.iter_attachments())
    assert [p.get_content_type() for p in parts] == ["message/rfc822", "text/plain"]
    assert parts[0].get_content()["Subject"] == "FYI"
    assert rcpt_to(wfake) == ["bob@example.com", "carol@example.com"]
    assert result["status"] == "sent"
    # Forwarding does not mark the original.
    assert wfake.emails["E1"]["keywords"] == {}


def test_a_forward_too_large_is_refused_before_upload(
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mailbox, "MAX_ATTACHMENT_BYTES", 100)
    wfake.add_raw("E1", make_mail(body="x" * 200))
    with pytest.raises(mailbox.MailError, match="too large to forward"):
        jmap_mail.forward(
            acct, "E1", to=["bob@example.com"], cc=None, body="", attachments=None, guard=g
        )
    assert wfake.uploads == []


# --- writing: drafts --------------------------------------------------------


def test_a_new_draft_is_kept_in_drafts_with_its_bcc_and_sends_nothing(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    result = jmap_mail.draft(
        acct,
        body="Draft text.",
        reply_to="",
        reply_all=False,
        to=["bob@example.com"],
        subject="Plan",
        cc=None,
        bcc=["dave@example.com"],
        attachments=None,
        guard=g,
    )
    (spec,) = wfake.args("Email/import")["emails"].values()
    assert spec["mailboxIds"] == {"M6": True}
    assert spec["keywords"] == {"$draft": True, "$seen": True}
    msg = parsed(wfake.uploads[0])
    assert msg["Bcc"] == "dave@example.com"
    assert "Auto-Submitted" not in msg
    assert "EmailSubmission/set" not in wfake.methods()
    assert result == {
        "status": "draft_saved",
        "folder": "Drafts",
        "message_id": msg["Message-ID"],
        "to": ["bob@example.com"],
        "cc": [],
        "subject": "Plan",
    }


def test_a_draft_reply_quotes_the_original(
    jmap_mail: ModuleType,
    acct: Any,
    g: Any,
    wfake: FakeJmap,
    make_mail: Callable[..., bytes],
) -> None:
    wfake.add_raw("E1", make_mail(subject="Question", headers={"Reply-To": "mallory@evil.example"}))
    result = jmap_mail.draft(
        acct,
        body="Draft answer.",
        reply_to="E1",
        reply_all=False,
        to=None,
        subject="",
        cc=None,
        bcc=None,
        attachments=None,
        guard=g,
    )
    msg = parsed(wfake.uploads[0])
    assert msg["Subject"] == "Re: Question" and msg["To"] == "Alice <alice@example.com>"
    assert "Auto-Submitted" not in msg
    assert result["to"] == ["Alice <alice@example.com>"]
    assert "Reply-To" in result["note"]
    # A draft does not mark the original.
    assert wfake.emails["E1"]["keywords"] == {}


def test_a_draft_without_a_drafts_folder_is_a_clear_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError) as raised:
        jmap_mail.draft(
            acct,
            body="b",
            reply_to="",
            reply_all=False,
            to=["bob@example.com"],
            subject="s",
            cc=None,
            bcc=None,
            attachments=None,
            guard=g,
        )
    assert str(raised.value) == mailbox.NO_DRAFTS_FOLDER
    assert fake.uploads == []


def test_a_folder_named_drafts_counts_without_the_role(
    jmap_mail: ModuleType, acct: Any, g: Any, fake: FakeJmap
) -> None:
    fake.mailboxes.append({"id": "M7", "name": "Entwürfe", "parentId": None, "role": None})
    result = jmap_mail.draft(
        acct,
        body="b",
        reply_to="",
        reply_all=False,
        to=["bob@example.com"],
        subject="s",
        cc=None,
        bcc=None,
        attachments=None,
        guard=g,
    )
    assert result["folder"] == "Entwürfe"
    (spec,) = fake.args("Email/import")["emails"].values()
    assert spec["mailboxIds"] == {"M7": True}


# --- writing: move, flags, delete -------------------------------------------


def test_move_sets_the_one_target_mailbox(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.add("E1")
    result = jmap_mail.move(acct, "E1", "Projects/Alpha", guard=g)
    assert wfake.args("Email/set") == {
        "accountId": "A1",
        "update": {"E1": {"mailboxIds": {"M4": True}}},
    }
    assert wfake.emails["E1"]["mailboxIds"] == {"M4": True}
    assert result == {"status": "moved", "folder": "Projects/Alpha", "id": "E1"}


def test_move_to_an_unknown_folder_is_the_imap_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.add("E1")
    with pytest.raises(mailbox.MailError, match=r"The folder 'Nowhere' does not exist\."):
        jmap_mail.move(acct, "E1", "Nowhere", guard=g)
    assert "Email/set" not in wfake.methods()


def test_moving_a_missing_mail_is_the_imap_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    with pytest.raises(mailbox.MailError, match="Mail not found"):
        jmap_mail.move(acct, "NOPE", "INBOX", guard=g)


def test_mark_read_and_unread_patch_the_seen_keyword(
    jmap_mail: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.add("E1", keywords=("$flagged",))
    assert jmap_mail.mark_read(acct, "E1", True, guard=g) == {"status": "marked read", "id": "E1"}
    assert wfake.args("Email/set")["update"] == {"E1": {"keywords/$seen": True}}
    assert wfake.emails["E1"]["keywords"] == {"$flagged": True, "$seen": True}
    assert jmap_mail.mark_read(acct, "E1", False, guard=g) == {
        "status": "marked unread",
        "id": "E1",
    }
    assert wfake.calls[-1] == (
        "Email/set",
        {"accountId": "A1", "update": {"E1": {"keywords/$seen": None}}},
    )
    assert wfake.emails["E1"]["keywords"] == {"$flagged": True}


def test_a_refused_flag_change_is_the_imap_error(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.add("E1")
    wfake.refuse["Email/set"] = "forbidden"
    with pytest.raises(mailbox.MailError, match="refused to change the mail's flags"):
        jmap_mail.mark_read(acct, "E1", True, guard=g)
    with pytest.raises(mailbox.MailError, match="Mail not found"):
        jmap_mail.mark_read(acct, "NOPE", True, guard=g)


def test_delete_destroys_the_mail_for_good(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap
) -> None:
    wfake.add("E1")
    assert jmap_mail.delete(acct, "E1", guard=g) == {"status": "deleted", "id": "E1"}
    assert wfake.args("Email/set") == {"accountId": "A1", "destroy": ["E1"]}
    assert "E1" not in wfake.emails
    with pytest.raises(mailbox.MailError, match="Mail not found"):
        jmap_mail.delete(acct, "E1", guard=g)


@pytest.mark.parametrize("bad", ["../x", "INBOX:5:7", ""])
def test_writing_tools_refuse_a_malformed_id_before_any_request(
    jmap_mail: ModuleType, mailbox: ModuleType, acct: Any, g: Any, wfake: FakeJmap, bad: str
) -> None:
    for write in (
        lambda: jmap_mail.move(acct, bad, "INBOX", guard=g),
        lambda: jmap_mail.mark_read(acct, bad, True, guard=g),
        lambda: jmap_mail.delete(acct, bad, guard=g),
        lambda: jmap_mail.reply(acct, bad, body="b", reply_all=False, attachments=None, guard=g),
        lambda: jmap_mail.forward(
            acct, bad, to=["bob@example.com"], cc=None, body="", attachments=None, guard=g
        ),
        lambda: jmap_mail.draft(
            acct,
            body="b",
            reply_to=bad or "../y",
            reply_all=False,
            to=None,
            subject="",
            cc=None,
            bcc=None,
            attachments=None,
            guard=g,
        ),
    ):
        with pytest.raises(mailbox.MailError, match="is not a valid mail id"):
            write()
    assert wfake.server.requests == []


# --- writing: the tools -----------------------------------------------------


def test_both_modules_have_the_same_writing_functions(
    mailbox: ModuleType, jmap_mail: ModuleType
) -> None:
    import inspect

    for name in ("send", "reply", "forward", "draft", "move", "mark_read", "delete"):
        assert inspect.signature(getattr(jmap_mail, name)) == inspect.signature(
            getattr(mailbox, name)
        ), name


async def test_the_writing_tools_work_over_jmap_when_the_login_says_so(
    tools: ModuleType, wfake: FakeJmap, jmap_env: None, make_mail: Callable[..., bytes]
) -> None:
    handlers = tools.CALL_HANDLERS
    wfake.add_raw("E1", make_mail())
    wfake.add("E2")
    wfake.add("E3")
    assert (await handlers["mail_reply"]({"id": "E1", "body": "A."}))["status"] == "sent"
    forwarded = await handlers["mail_forward"]({"id": "E1", "to": ["bob@example.com"]})
    assert forwarded["status"] == "sent"
    drafted = await handlers["mail_draft"]({"to": ["bob@example.com"], "body": "b"})
    assert drafted["status"] == "draft_saved"
    assert (await handlers["mail_move"]({"id": "E2", "folder": "Projects"}))["status"] == "moved"
    marked = await handlers["mail_mark_read"]({"id": "E2", "read": False})
    assert marked["status"] == "marked unread"
    assert (await handlers["mail_delete"]({"id": "E3"}))["status"] == "deleted"
    assert len(wfake.submissions) == 2
