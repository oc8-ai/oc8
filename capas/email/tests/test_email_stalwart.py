"""The JMAP mail tools against a real Stalwart server (`stalwart_server` in
conftest, which needs Docker and skips without it).

The tools run through their handlers (`tools.CALL_HANDLERS`), with the login
in the bridge's environment as core sets it, and the bridge's own guard and
TLS: the session's URLs, the certificate check against the login's CA and
the scope of the credentials are the production ones. Mail from outside comes
in over SMTP, as another mail server would hand it over.

The server lives for the whole session, so each test tells its mail apart by
a subject of its own.
"""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest

from oc8.credentials.errors import CredentialCheckFailed

from .conftest import AGENT, ALICE, FRONT_HOST, Stalwart, raw_mail

#: How long delivered mail may take to show up.
DELIVERY_SECONDS = 60
LABEL = f"JMAP at {FRONT_HOST} · calendars (JMAP) · contacts (JMAP)"


def unique(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:10]}"


@pytest.fixture
def agent_env(
    stalwart: Stalwart, mailbox: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """The bridge's environment for agent's JMAP login on Stalwart."""
    values = stalwart.fields(AGENT)
    for env_name, field in mailbox.ENV_FIELDS.items():
        if field in values:
            monkeypatch.setenv(env_name, values[field])
        else:
            monkeypatch.delenv(env_name, raising=False)
    return values


def account_of(mailbox: ModuleType, stalwart: Stalwart, user: dict[str, str]) -> Any:
    return mailbox.Account.from_fields(stalwart.fields(user))


def search(
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    user: dict[str, str],
    subject: str,
    folder: str = "INBOX",
) -> list[dict[str, Any]]:
    """`user`'s mail in `folder` with `subject`, read straight through
    `jmap_mail` (for the other side of a conversation)."""
    return list(
        jmap_mail.search(
            account_of(mailbox, stalwart, user),
            folder=folder,
            sender="",
            to="",
            subject=subject,
            text="",
            since="",
            before="",
            unread_only=False,
            limit=10,
            guard=mailbox.default_guard,
        )
    )


def arrived(find: Callable[[], list[dict[str, Any]]], what: str) -> list[dict[str, Any]]:
    """What `find()` finds, once it finds something: delivery is
    asynchronous."""
    deadline = time.monotonic() + DELIVERY_SECONDS
    while True:
        found = find()
        if found:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not arrive in {DELIVERY_SECONDS} s")
        time.sleep(0.5)


async def soon(tools: ModuleType, args: dict[str, Any]) -> list[dict[str, Any]]:
    """`mail_search` through its handler, once it finds something: Stalwart
    indexes new mail for search a moment after it is stored."""
    deadline = time.monotonic() + DELIVERY_SECONDS
    while True:
        found = list(await tools.CALL_HANDLERS["mail_search"](args))
        if found or time.monotonic() > deadline:
            return found
        await asyncio.sleep(0.5)


def no_secret(value: Any) -> None:
    text = repr(value)
    for user in (AGENT, ALICE):
        assert user["password"] not in text


def deliver(stalwart: Stalwart, subject: str, **kwargs: Any) -> str:
    """Hand a mail from outside to agent over SMTP; its Message-ID."""
    message_id = f"<{uuid.uuid4().hex}@outside.test>"
    kwargs.setdefault("sender", "Bob <bob@outside.test>")
    stalwart.deliver(
        raw_mail(subject=subject, message_id=message_id, **kwargs),
        sender="bob@outside.test",
        recipients=[AGENT["address"]],
    )
    return message_id


# --- "Save & test" -------------------------------------------------------------


async def test_save_and_test_with_the_session_url(
    credential: ModuleType, stalwart: Stalwart, allow_loopback: None
) -> None:
    assert await credential.validate_mail_account(stalwart.fields()) == LABEL


async def test_save_and_test_with_only_the_server_address(
    credential: ModuleType, stalwart: Stalwart, allow_loopback: None
) -> None:
    # `/.well-known/jmap` is added; Stalwart redirects to `/jmap/session` on
    # its own origin.
    values = stalwart.fields(jmap_url=stalwart.base)
    assert await credential.validate_mail_account(values) == LABEL


async def test_save_and_test_checks_caldav_and_carddav_on_the_server(
    credential: ModuleType, stalwart: Stalwart, allow_loopback: None
) -> None:
    values = stalwart.fields(caldav_url=stalwart.base, carddav_url=stalwart.base)
    label = await credential.validate_mail_account(values)
    assert label == f"JMAP at {FRONT_HOST} · CalDAV at {FRONT_HOST} · CardDAV at {FRONT_HOST}"


def test_discovery_by_the_sender_domain(
    jmap: ModuleType, mailbox: ModuleType, stalwart: Stalwart, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sender's domain, example.com, is mapped to the server by the guard;
    # its session then names `localhost` for the API, which joins the scope.
    monkeypatch.setattr(jmap, "WELL_KNOWN_PORT", stalwart.https_port)
    acct = mailbox.Account.from_fields(stalwart.fields(jmap_url=""))
    assert jmap.session_url(acct) == f"https://example.com:{stalwart.https_port}/.well-known/jmap"
    assert jmap.check(acct, guard=lambda host: ["127.0.0.1"]) == LABEL


async def test_save_and_test_reports_a_wrong_password_without_it(
    credential: ModuleType, stalwart: Stalwart, allow_loopback: None
) -> None:
    wrong = "Not-the-pw_123"
    with pytest.raises(CredentialCheckFailed) as caught:
        await credential.validate_mail_account(stalwart.fields(password=wrong))
    assert caught.value.reason == "auth"
    assert wrong not in f"{caught.value} {caught.value.detail}"


# --- reading -------------------------------------------------------------------


async def test_delivered_mail_is_found_read_and_its_attachment_fetched(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Invoice")
    pdf = b"%PDF-1.4\n" + bytes(range(256)) * 8
    deliver(
        stalwart,
        subject,
        body="Hello agent,\nthe invoice is attached.\n",
        attachments=[("invoice.pdf", "application/pdf", pdf)],
    )
    arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)
    handlers = tools.CALL_HANDLERS
    [hit] = await handlers["mail_search"]({"subject": subject})
    assert hit["from"] == "Bob <bob@outside.test>"
    assert hit["to"] == AGENT["address"] and hit["unread"] is True

    folders = {f["name"]: f for f in await handlers["mail_list_folders"]({})}
    assert {name: f["special_use"] for name, f in folders.items()} == {
        "Inbox": [],
        "Drafts": ["\\Drafts"],
        "Sent Items": ["\\Sent"],
        "Deleted Items": ["\\Trash"],
        "Junk Mail": ["\\Junk"],
    }

    [by_text] = await handlers["mail_search"]({"text": "invoice is attached", "subject": subject})
    assert by_text["id"] == hit["id"] and "invoice" in by_text["snippet"].lower()

    mail = await handlers["mail_get"]({"id": hit["id"]})
    assert mail["subject"] == subject and mail["folder"] == "Inbox"
    assert mail["text"].strip() == "Hello agent,\nthe invoice is attached."
    assert [(a["id"], a["name"], a["type"]) for a in mail["attachments"]] == [
        ("1", "invoice.pdf", "application/pdf")
    ]

    found = await handlers["mail_get_attachment"]({"id": hit["id"], "attachment_id": "1"})
    assert isinstance(found, tools.FileContent)
    assert (found.name, found.mime_type, found.data) == ("invoice.pdf", "application/pdf", pdf)
    no_secret([folders, hit, mail, found.details])


# --- writing -------------------------------------------------------------------


async def test_a_send_with_bcc_reaches_alice_and_keeps_a_sent_copy(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Quarterly numbers")
    result = await tools.CALL_HANDLERS["mail_send"](
        {
            "to": ["nobody@outside.test"],
            "bcc": [ALICE["address"]],
            "subject": subject,
            "body": "The numbers are in.",
        }
    )
    assert result["status"] == "sent" and result["recipients"] == 2, result
    assert result["sent_folder"] == "Sent Items"
    assert "Bcc" in result["note"]

    [received] = arrived(
        lambda: search(jmap_mail, mailbox, stalwart, ALICE, subject), "alice's Bcc copy"
    )
    alice = account_of(mailbox, stalwart, ALICE)
    got = jmap_mail.get(alice, received["id"], guard=mailbox.default_guard)
    assert got["from"].endswith(f"<{AGENT['address']}>")
    assert got["to"] == "nobody@outside.test" and got["cc"] == ""
    assert got["text"].strip() == "The numbers are in."

    [kept] = await soon(tools, {"folder": "Sent Items", "subject": subject})
    assert kept["unread"] is False
    assert await tools.CALL_HANDLERS["mail_search"]({"folder": "Drafts", "subject": subject}) == []
    no_secret([result, got, kept])


async def test_a_reply_reaches_the_sender_and_marks_the_original_answered(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Question")
    message_id = deliver(stalwart, subject, sender="Alice <alice@example.com>")
    [original] = arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)
    assert original["answered"] is False

    result = await tools.CALL_HANDLERS["mail_reply"]({"id": original["id"], "body": "Yes."})
    assert result["status"] == "sent", result

    [after] = await tools.CALL_HANDLERS["mail_search"]({"subject": subject, "folder": "INBOX"})
    assert after["id"] == original["id"]
    assert after["answered"] is True and after["unread"] is False

    [answer] = arrived(
        lambda: search(jmap_mail, mailbox, stalwart, ALICE, f"Re: {subject}"), "the reply"
    )
    alice = account_of(mailbox, stalwart, ALICE)
    got = jmap_mail.get(alice, answer["id"], guard=mailbox.default_guard)
    assert got["in_reply_to"] == message_id
    assert got["text"].startswith("Yes.")


async def test_a_draft_lands_in_drafts_and_is_not_sent(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Draft")
    result = await tools.CALL_HANDLERS["mail_draft"](
        {"to": [ALICE["address"]], "bcc": ["boss@outside.test"], "subject": subject, "body": "Hm."}
    )
    assert result["status"] == "draft_saved" and result["folder"] == "Drafts", result

    [draft] = await soon(tools, {"folder": "Drafts", "subject": subject})
    got = await tools.CALL_HANDLERS["mail_get"]({"id": draft["id"]})
    assert got["folder"] == "Drafts" and got["to"] == ALICE["address"]
    assert got["text"].startswith("Hm.")
    await asyncio.sleep(2)
    assert search(jmap_mail, mailbox, stalwart, ALICE, subject) == []


# --- the new-mail trigger ------------------------------------------------------


async def test_the_poll_hands_on_delivered_mail_exactly_once(
    source: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    allow_loopback: None,
) -> None:
    login = stalwart.fields()
    config = {"folder": "INBOX"}
    first = await source.poll(login, config, None)
    assert first.events == [] and first.next_cursor["jmap"] == 1

    subject = unique("Trigger")
    message_id = deliver(stalwart, subject)
    arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)

    second = await source.poll(login, config, first.next_cursor)
    assert [e.payload["subject"] for e in second.events] == [subject]
    event = second.events[0]
    assert event.payload["message_id"] == message_id
    assert event.payload["folder"] == "Inbox"
    assert event.payload["from"] == "Bob <bob@outside.test>"
    no_secret([event.payload, event.summary, second.next_cursor])

    third = await source.poll(login, config, second.next_cursor)
    assert third.events == [] and third.skipped == []


async def test_forward_move_mark_and_delete(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Grüße aus Köln")
    deliver(
        stalwart,
        subject,
        body="Schöne Grüße.\n",
        attachments=[("Übersicht März.txt", "text/plain", b"Zeile 1\nZeile 2\n")],
    )
    [hit] = arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)
    handlers = tools.CALL_HANDLERS

    mail = await handlers["mail_get"]({"id": hit["id"]})
    assert mail["subject"] == subject
    assert [a["name"] for a in mail["attachments"]] == ["Übersicht März.txt"]
    text = await handlers["mail_get_attachment"]({"id": hit["id"], "attachment_id": "1"})
    assert text.details["content"] == "Zeile 1\nZeile 2\n"

    forwarded = await handlers["mail_forward"](
        {"id": hit["id"], "to": [ALICE["address"]], "body": "FYI"}
    )
    assert forwarded["status"] == "sent", forwarded
    [copy] = arrived(
        lambda: search(jmap_mail, mailbox, stalwart, ALICE, f"Fwd: {subject}"), "the forward"
    )
    alice = account_of(mailbox, stalwart, ALICE)
    got = jmap_mail.get(alice, copy["id"], guard=mailbox.default_guard)
    assert got["text"].startswith("FYI")
    assert [a["type"] for a in got["attachments"]][:1] == ["message/rfc822"]

    assert (await handlers["mail_mark_read"]({"id": hit["id"]}))["status"] == "marked read"
    [read] = await handlers["mail_search"]({"subject": subject})
    assert read["unread"] is False
    await handlers["mail_mark_read"]({"id": hit["id"], "read": False})
    assert await handlers["mail_search"]({"subject": subject, "unread_only": True}) != []

    with pytest.raises(mailbox.MailError, match="is deleting it"):
        await handlers["mail_move"]({"id": hit["id"], "folder": "Deleted Items"})
    moved = await handlers["mail_move"]({"id": hit["id"], "folder": "Junk Mail"})
    assert moved == {"status": "moved", "folder": "Junk Mail", "id": hit["id"]}
    assert await handlers["mail_search"]({"subject": subject}) == []
    [there] = await handlers["mail_search"]({"folder": "Junk Mail", "subject": subject})
    assert there["id"] == hit["id"]

    assert (await handlers["mail_delete"]({"id": hit["id"]}))["status"] == "deleted"
    with pytest.raises(mailbox.MailError, match="not found"):
        await handlers["mail_get"]({"id": hit["id"]})


async def test_search_by_date_and_an_html_only_mail(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Newsletter")
    deliver(stalwart, subject, html="<p>Hello <b>agent</b></p><script>x()</script>")
    [hit] = arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)
    handlers = tools.CALL_HANDLERS
    mail = await handlers["mail_get"]({"id": hit["id"]})
    assert "Hello agent" in " ".join(mail["text"].split()) and "x()" not in mail["text"]

    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert [
        h["id"] for h in await handlers["mail_search"]({"subject": subject, "since": today})
    ] == [hit["id"]]
    assert await handlers["mail_search"]({"subject": subject, "before": today}) == []


async def test_a_reply_to_all_with_a_file_reaches_everyone_once(
    tools: ModuleType,
    jmap_mail: ModuleType,
    mailbox: ModuleType,
    stalwart: Stalwart,
    agent_env: dict[str, str],
) -> None:
    subject = unique("Planning")
    # From alice, to agent and (again) alice: the reply-all names alice once.
    deliver(
        stalwart,
        subject,
        sender="Alice <alice@example.com>",
        to=f"{AGENT['address']}, {ALICE['address']}",
    )
    [original] = arrived(lambda: search(jmap_mail, mailbox, stalwart, AGENT, subject), subject)
    data = bytes(range(256)) * 40
    result = await tools.CALL_HANDLERS["mail_reply"](
        {
            "id": original["id"],
            "body": "See the file.",
            "reply_all": True,
            "attachments": [
                {
                    "name": "plan.bin",
                    "type": "application/octet-stream",
                    "content_base64": base64.b64encode(data).decode(),
                }
            ],
        }
    )
    assert result["status"] == "sent" and result["recipients"] == 1, result

    [answer] = arrived(
        lambda: search(jmap_mail, mailbox, stalwart, ALICE, f"Re: {subject}"), "the reply"
    )
    alice = account_of(mailbox, stalwart, ALICE)
    got = jmap_mail.get(alice, answer["id"], guard=mailbox.default_guard)
    assert [a["name"] for a in got["attachments"]] == ["plan.bin"]
    fetched = jmap_mail.get_attachment(alice, answer["id"], "1", guard=mailbox.default_guard)
    assert fetched["data"] == data
    # Exactly one copy reached alice.
    await asyncio.sleep(2)
    assert len(search(jmap_mail, mailbox, stalwart, ALICE, f"Re: {subject}")) == 1
