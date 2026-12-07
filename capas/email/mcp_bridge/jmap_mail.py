"""Reading mail over JMAP (RFC 8621): folders, search, one mail, one
attachment. The functions have the names, arguments and answers of their
IMAP twins in `mailbox.py`, so `tools.py` picks a module by the login's
protocol and nothing above it can tell which one answered.

What is shared with IMAP is reused, not copied: HTML to text, the 20,000
character cut with its note, attachment names, the text codecs, the size
limits and the error wording.

Ids:

* A mail id is the JMAP `Email` id, as the server gives it. It is checked
  to be 1 to 255 of `A-Z a-z 0-9 _ -` (RFC 8620 §1.2), so it can never be
  mistaken for an IMAP id (`<folder>:<uidvalidity>:<uid>`).
* An attachment id is the attachment's position, from 1, in the `Email`'s
  `attachments` list, the same contract as on IMAP.

Every call opens one `WebClient` and one session (`jmap.py`), so the
client's rules hold: https only, hosts guarded, credentials only to the
session's own hosts, bounded answers, no secret in any error.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from email.headerregistry import Address
from email.utils import format_datetime
from typing import Any

from . import jmap
from .mailbox import (
    _TEXT_TYPES,
    DEFAULT_SEARCH_LIMIT,
    MAX_ATTACHMENT_BYTES,
    MAX_DECODE_BYTES,
    MAX_SEARCH_LIMIT,
    MAX_TEXT_CHARS,
    Account,
    Guard,
    MailError,
    _attachment_name,
    _codec,
    _imap_date,
    _one_line,
    _size,
    html_to_text,
    truncate,
)
from .webclient import WebClient

_USING = [jmap.CORE, jmap.MAIL]
#: A JMAP `Id` (RFC 8620 §1.2).
_EMAIL_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
#: The JMAP mailbox roles that IMAP reports as SPECIAL-USE flags (RFC 6154).
_SPECIAL_USE = {
    "all": "\\All",
    "archive": "\\Archive",
    "drafts": "\\Drafts",
    "flagged": "\\Flagged",
    "junk": "\\Junk",
    "sent": "\\Sent",
    "trash": "\\Trash",
}
#: Parent links followed at most, so a server's cyclic tree costs nothing.
_MAX_FOLDER_DEPTH = 50
_MARK = re.compile(r"</?mark>", re.I)
_NOT_FOUND = "Mail not found; it may have been moved or deleted."

_PART_PROPERTIES = ["partId", "blobId", "size", "name", "type", "charset", "disposition"]
_SEARCH_PROPERTIES = [
    "id",
    "from",
    "to",
    "subject",
    "sentAt",
    "receivedAt",
    "messageId",
    "keywords",
    "size",
    "preview",
]
_GET_PROPERTIES = [
    "id",
    "mailboxIds",
    "keywords",
    "from",
    "to",
    "cc",
    "replyTo",
    "subject",
    "sentAt",
    "receivedAt",
    "messageId",
    "inReplyTo",
    "textBody",
    "htmlBody",
    "bodyValues",
    "attachments",
]


# --- the session ------------------------------------------------------------


def _open(account: Account, guard: Guard | None) -> tuple[WebClient, jmap.Session, str]:
    """A client for this one call, the session and the mail account's id."""
    client = jmap.client_for(account, guard)
    session = jmap.discover_session(account, client)
    account_id = session.account_for(jmap.MAIL)
    if jmap.MAIL not in session.capabilities or account_id is None:
        raise MailError("The JMAP server offers no mail account for this login.")
    return client, session, account_id


def _answer(answers: Sequence[tuple[str, dict[str, Any]]], method: str) -> dict[str, Any]:
    for name, arguments in answers:
        if name == method:
            return arguments
    raise MailError(f"The JMAP server did not answer {method}.")


def _list(arguments: Mapping[str, Any]) -> list[dict[str, Any]]:
    found = arguments.get("list")
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def _mail_id(value: str) -> str:
    text = str(value)
    if not _EMAIL_ID.fullmatch(text):
        raise MailError(
            f"{value!r} is not a valid mail id; take the id from mail_search or mail_get."
        )
    return text


# --- folders ----------------------------------------------------------------


def _mailbox_call(account_id: str) -> tuple[str, dict[str, Any]]:
    properties = ["id", "name", "parentId", "role"]
    return "Mailbox/get", {"accountId": account_id, "ids": None, "properties": properties}


def _folders(mailboxes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`{id, name, role}` per mailbox, `name` being the full path joined
    with `/`, sorted by it."""
    by_id = {str(m.get("id")): m for m in mailboxes if isinstance(m.get("id"), str)}
    out: list[dict[str, Any]] = []
    for mailbox_id, mailbox in by_id.items():
        names: list[str] = []
        current: Mapping[str, Any] | None = mailbox
        seen: set[str] = set()
        while current is not None and len(names) < _MAX_FOLDER_DEPTH:
            names.append(_one_line(str(current.get("name") or ""), 200))
            seen.add(str(current.get("id")))
            parent = current.get("parentId")
            current = by_id.get(parent) if isinstance(parent, str) else None
            if current is not None and str(current.get("id")) in seen:
                break
        role = mailbox.get("role")
        out.append(
            {
                "id": mailbox_id,
                "name": "/".join(reversed(names)),
                "role": role.lower() if isinstance(role, str) else "",
            }
        )
    return sorted(out, key=lambda folder: folder["name"])


def _fetch_folders(
    client: WebClient, session: jmap.Session, account_id: str
) -> list[dict[str, Any]]:
    answers = jmap.call(client, session, _USING, [_mailbox_call(account_id)])
    return _folders(_list(_answer(answers, "Mailbox/get")))


def _resolve(folders: Sequence[Mapping[str, Any]], folder: str) -> str:
    """The mailbox id for `folder`: INBOX (in any case) is the mailbox with
    the inbox role, else one named INBOX in any case; any other name is the
    full path, case-sensitive."""
    if folder.upper() == "INBOX":
        for found in folders:
            if found["role"] == "inbox":
                return str(found["id"])
        # No mailbox has the inbox role: one named INBOX, in any case.
        for found in folders:
            if str(found["name"]).upper() == "INBOX":
                return str(found["id"])
    for found in folders:
        if found["name"] == folder:
            return str(found["id"])
    raise MailError(f"The folder {folder!r} does not exist.")


def list_folders(account: Account, *, guard: Guard | None = None) -> list[dict[str, Any]]:
    client, session, account_id = _open(account, guard)
    return [
        {
            "name": found["name"],
            "special_use": [_SPECIAL_USE[found["role"]]] if found["role"] in _SPECIAL_USE else [],
        }
        for found in _fetch_folders(client, session, account_id)
    ]


# --- what a mail shows ------------------------------------------------------


def _addresses(value: Any) -> str:
    """A JMAP `EmailAddress[]` as the header would read: `Name <a@b>, c@d`."""
    shown: list[str] = []
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        email = str(entry.get("email") or "")
        if not name:
            shown.append(email)
            continue
        try:
            shown.append(str(Address(display_name=name, addr_spec=email)))
        except Exception:  # a server's odd address: shown as given
            shown.append(f"{name} <{email}>")
    return _one_line(", ".join(shown))


def _ids(value: Any) -> str:
    """A JMAP `messageId`/`inReplyTo` list as the header would read."""
    ids = [f"<{v}>" for v in value if isinstance(v, str)] if isinstance(value, list) else []
    return _one_line(" ".join(ids))


def _date(email: Mapping[str, Any]) -> str:
    """The mail's date as a Date header reads (RFC 5322): its `sentAt`,
    else when the server received it."""
    for key in ("sentAt", "receivedAt"):
        value = email.get(key)
        if isinstance(value, str):
            try:
                return format_datetime(datetime.fromisoformat(value))
            except (ValueError, TypeError):
                continue
    return ""


def _keyword(email: Mapping[str, Any], keyword: str) -> bool:
    keywords = email.get("keywords")
    return isinstance(keywords, dict) and keywords.get(keyword) is True


def _text(value: Any, limit: int = 500) -> str:
    return _one_line(value if isinstance(value, str) else "", limit)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _snippet(value: Any) -> str:
    """A search snippet's text: HTML with `<mark>` around the hits."""
    return _text(html.unescape(_MARK.sub("", value)) if isinstance(value, str) else "")


# --- search -----------------------------------------------------------------


def _utc_midnight(value: str) -> str:
    _imap_date(value)  # the same check and wording as on IMAP
    return f"{value[:10]}T00:00:00Z"


def search(
    account: Account,
    *,
    folder: str = "INBOX",
    sender: str = "",
    to: str = "",
    subject: str = "",
    text: str = "",
    since: str = "",
    before: str = "",
    unread_only: bool = False,
    limit: int = DEFAULT_SEARCH_LIMIT,
    guard: Guard | None = None,
) -> list[dict[str, Any]]:
    """Newest first, at most `limit` (1 to 100)."""
    limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    condition: dict[str, Any] = {}
    for key, value in (("from", sender), ("to", to), ("subject", subject), ("text", text)):
        if value:
            condition[key] = value
    if since:
        condition["after"] = _utc_midnight(since)
    if before:
        condition["before"] = _utc_midnight(before)
    if unread_only:
        condition["notKeyword"] = "$seen"
    client, session, account_id = _open(account, guard)
    condition = {
        "inMailbox": _resolve(_fetch_folders(client, session, account_id), folder or "INBOX"),
        **condition,
    }
    limit = min(limit, session.limit("maxObjectsInGet"))
    calls: list[tuple[str, dict[str, Any]]] = [
        (
            "Email/query",
            {
                "accountId": account_id,
                "filter": condition,
                "sort": [{"property": "receivedAt", "isAscending": False}],
                "collapseThreads": False,
                "limit": limit,
            },
        ),
        (
            "Email/get",
            {
                "accountId": account_id,
                "#ids": {"resultOf": "c0", "name": "Email/query", "path": "/ids"},
                "properties": _SEARCH_PROPERTIES,
            },
        ),
    ]
    if text:
        calls.append(
            (
                "SearchSnippet/get",
                {
                    "accountId": account_id,
                    "filter": condition,
                    "#emailIds": {"resultOf": "c0", "name": "Email/query", "path": "/ids"},
                },
            )
        )
    answers = jmap.call(client, session, _USING, calls)
    found_ids = _answer(answers, "Email/query").get("ids")
    order = [i for i in found_ids if isinstance(i, str)] if isinstance(found_ids, list) else []
    emails = {e.get("id"): e for e in _list(_answer(answers, "Email/get"))}
    snippets: dict[Any, Any] = {}
    if text:
        found = _list(_answer(answers, "SearchSnippet/get"))
        snippets = {s.get("emailId"): s.get("preview") for s in found}
    out: list[dict[str, Any]] = []
    for email_id in order[:limit]:
        email = emails.get(email_id)
        if email is None or not _EMAIL_ID.fullmatch(email_id):
            continue
        hit = {
            "id": email_id,
            "from": _addresses(email.get("from")),
            "to": _addresses(email.get("to")),
            "subject": _text(email.get("subject")),
            "date": _date(email),
            "message_id": _ids(email.get("messageId")),
            "unread": not _keyword(email, "$seen"),
            "answered": _keyword(email, "$answered"),
            "size": _int(email.get("size")),
        }
        if text:
            hit["snippet"] = _snippet(snippets.get(email_id)) or _text(email.get("preview"))
        out.append(hit)
    return out


# --- one mail ---------------------------------------------------------------


def _email(
    client: WebClient,
    session: jmap.Session,
    account_id: str,
    mail_id: str,
    properties: list[str],
    extra: Mapping[str, Any] | None = None,
    *,
    with_folders: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The mail `mail_id` with `properties` (and the folders, when asked)."""
    calls: list[tuple[str, dict[str, Any]]] = []
    if with_folders:
        calls.append(_mailbox_call(account_id))
    calls.append(
        (
            "Email/get",
            {
                "accountId": account_id,
                "ids": [mail_id],
                "properties": properties,
                "bodyProperties": _PART_PROPERTIES,
                **(extra or {}),
            },
        )
    )
    answers = jmap.call(client, session, _USING, calls)
    found = [e for e in _list(_answer(answers, "Email/get")) if e.get("id") == mail_id]
    if not found:
        raise MailError(_NOT_FOUND)
    folders = _folders(_list(_answer(answers, "Mailbox/get"))) if with_folders else []
    return found[0], folders


def _first_value(email: Mapping[str, Any], key: str, mime: str) -> str | None:
    """The text of the first `mime` part in `email[key]` the server sent."""
    values = email.get("bodyValues")
    parts = email.get(key)
    if not isinstance(values, dict) or not isinstance(parts, list):
        return None
    for part in parts:
        if not isinstance(part, dict) or str(part.get("type") or "").lower() != mime:
            continue
        value = values.get(part.get("partId"))
        if isinstance(value, dict) and isinstance(value.get("value"), str):
            return str(value["value"])[:MAX_DECODE_BYTES]
    return None


def _body_text(email: Mapping[str, Any]) -> str:
    """The text as `mailbox.body_text` gives it: the first text/plain part,
    else the first text/html one converted to text."""
    text = _first_value(email, "textBody", "text/plain")
    if text is None:
        found = _first_value(email, "htmlBody", "text/html")
        if found is None:
            found = _first_value(email, "textBody", "text/html")
        text = html_to_text(found) if found is not None else ""
    return text.strip()


class _Part:
    """A JMAP `EmailBodyPart`, answering what `mailbox._attachment_name`
    asks of a MIME part."""

    def __init__(self, part: Mapping[str, Any]) -> None:
        self.part = part

    def get_filename(self) -> str | None:
        name = self.part.get("name")
        return name if isinstance(name, str) else None

    def get_content_type(self) -> str:
        """The part's media type when it is a well-formed `type/subtype`;
        anything else the server sends (free text, line breaks) is
        `application/octet-stream`."""
        mime = self.part.get("type")
        if isinstance(mime, str) and jmap._MIME_TYPE.fullmatch(mime):
            return mime.lower()
        return "application/octet-stream"

    def get_content_maintype(self) -> str:
        return self.get_content_type().partition("/")[0]

    def get_content_charset(self) -> str | None:
        charset = self.part.get("charset")
        return charset if isinstance(charset, str) else None


def _attachment_parts(email: Mapping[str, Any]) -> list[_Part]:
    found = email.get("attachments")
    return [_Part(p) for p in found if isinstance(p, dict)] if isinstance(found, list) else []


def get(account: Account, mail_id: str, *, guard: Guard | None = None) -> dict[str, Any]:
    mail_id = _mail_id(mail_id)
    client, session, account_id = _open(account, guard)
    email, folders = _email(
        client,
        session,
        account_id,
        mail_id,
        _GET_PROPERTIES,
        {
            "fetchTextBodyValues": True,
            "fetchHTMLBodyValues": True,
            "maxBodyValueBytes": 4 * MAX_TEXT_CHARS,
        },
        with_folders=True,
    )
    in_folders = email.get("mailboxIds")
    names = [
        found["name"]
        for found in folders
        if isinstance(in_folders, dict) and in_folders.get(found["id"]) is True
    ]
    text, truncated = truncate(_body_text(email))
    return {
        "id": mail_id,
        "folder": names[0] if names else None,
        "message_id": _ids(email.get("messageId")),
        "from": _addresses(email.get("from")),
        "to": _addresses(email.get("to")),
        "cc": _addresses(email.get("cc")),
        "reply_to": _addresses(email.get("replyTo")),
        "date": _date(email),
        "subject": _text(email.get("subject")),
        "in_reply_to": _ids(email.get("inReplyTo")),
        "unread": not _keyword(email, "$seen"),
        "text": text,
        "text_truncated": truncated,
        "attachments": [
            {
                "id": str(index),
                "name": _attachment_name(part, index),
                "type": part.get_content_type(),
                "size": _int(part.part.get("size")),
            }
            for index, part in enumerate(_attachment_parts(email), start=1)
        ],
    }


def _too_large(size: int | None) -> str:
    """The IMAP wording for an attachment over the limit; `size` is None
    when only reading showed it is larger than the server said."""
    shown = _size(size) if size is not None else f"more than {_size(MAX_ATTACHMENT_BYTES)}"
    return (
        f"This attachment is {shown}, larger than the "
        f"{_size(MAX_ATTACHMENT_BYTES)} that can be read."
    )


def get_attachment(
    account: Account, mail_id: str, attachment_id: str, *, guard: Guard | None = None
) -> dict[str, Any]:
    """One attachment, as `mailbox.get_attachment` gives it: its details,
    its bytes (`data`), and for a text type also its text, cut like a
    mail's (`text`, `text_truncated`). Too large is refused before any
    byte is downloaded, by the size the server gives, and again while
    reading."""
    mail_id = _mail_id(mail_id)
    client, session, account_id = _open(account, guard)
    email, _ = _email(client, session, account_id, mail_id, ["id", "attachments"])
    parts = _attachment_parts(email)
    try:
        index = int(str(attachment_id).strip())
        if index < 1:
            raise IndexError
        part = parts[index - 1]
    except (ValueError, IndexError):
        raise MailError(
            f"This mail has no attachment {attachment_id}; it has {len(parts)}. "
            "Take the attachment id from mail_get."
        ) from None
    size = _int(part.part.get("size"))
    if size > MAX_ATTACHMENT_BYTES:
        raise MailError(_too_large(size))
    blob_id = part.part.get("blobId")
    if not isinstance(blob_id, str) or not blob_id:
        raise MailError("The JMAP server gave no content for this attachment.")
    failure: MailError | None = None
    data = b""
    try:
        data = jmap.download(client, session, account_id, blob_id, max_bytes=MAX_ATTACHMENT_BYTES)
    except MailError as exc:
        if "too large" not in str(exc):
            raise
        failure = MailError(_too_large(None))
    if failure is not None:
        # Raised outside the handler: no cause and no context.
        raise failure
    mime = part.get_content_type()
    result: dict[str, Any] = {
        "id": mail_id,
        "attachment_id": str(index),
        "name": _attachment_name(part, index),
        "type": mime,
        "size": len(data),
        "data": data,
    }
    if part.get_content_maintype() == "text" or mime in _TEXT_TYPES:
        try:
            content = data.decode(_codec(part.get_content_charset()), "replace")
        except (UnicodeError, LookupError, ValueError):
            content = data.decode("utf-8", "replace")
        result["text"], result["text_truncated"] = truncate(content)
    return result
