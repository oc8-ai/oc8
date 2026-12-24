"""Mail over JMAP (RFC 8621): folders, search, one mail, one attachment,
and sending, replying, forwarding, drafts, moving, the read flag and
deleting. The functions have the names, arguments and answers of their
IMAP twins in `mailbox.py`, so `tools.py` picks a module by the login's
protocol and nothing above it can tell which one answered.

What is shared with IMAP is reused, not copied: HTML to text, the 20,000
character cut with its note, attachment names, the text codecs, the size
limits and the error wording, and every message this capa writes: the
MIME builders, Auto-Submitted, the 50-recipient limit, the attachment
limits, the thread headers and Reply-To followed only on the sender's own
domain. A reply or forward downloads the original's raw message and hands
it to those builders.

Sending (RFC 8621 §7):

1. The RFC 5322 message, without a Bcc header, is uploaded.
2. `Email/import` keeps it in Drafts, as `$draft` and `$seen`.
3. `EmailSubmission/set` sends it with the identity for the sender address
   and an explicit envelope: `mailFrom` is the sender address, `rcptTo`
   exactly the To, Cc and Bcc the tool computed, which is what the approval
   card showed. The server never derives recipients from headers, and an
   identity's own Bcc is not added.
4. On success the server moves it to Sent (`onSuccessUpdateEmail`) and
   drops `$draft`; with `sent_folder = "-"`, or no Sent folder, it drops the
   copy (`onSuccessDestroyEmail`).

The copy in Sent does not name the Bcc recipients (on IMAP it does); the
result says so. When the submission fails the mail is not sent and stays in
Drafts, and the error says so.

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
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

from . import jmap
from . import mailbox as _mailbox
from .mailbox import (
    _NOT_MARKED_NOTE,
    _TEXT_TYPES,
    DEFAULT_SEARCH_LIMIT,
    MAX_ATTACHMENT_BYTES,
    MAX_DECODE_BYTES,
    MAX_MESSAGE_BYTES,
    MAX_SEARCH_LIMIT,
    MAX_TEXT_CHARS,
    NO_DRAFTS_FOLDER,
    NO_SENT_COPY,
    NO_SENT_FOLDER_NOTE,
    TRASH_REFUSED,
    Account,
    Guard,
    MailError,
    Outgoing,
    _attach,
    _attachment_data,
    _attachment_name,
    _codec,
    _draft_message,
    _draft_result,
    _forward_message,
    _imap_date,
    _new_message,
    _one_line,
    _readable_size,
    _recipients,
    _reply_from_raw,
    _size,
    drafts_folder_of,
    html_to_text,
    is_trash_name,
    sent_folder_of,
    truncate,
)
from .webclient import TooLarge, WebClient

logger = logging.getLogger(__name__)

_USING = [jmap.CORE, jmap.MAIL]
_SEND_USING = [jmap.CORE, jmap.MAIL, jmap.SUBMISSION]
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


class _Gone(MailError):
    """The server has no mail by this id (any more)."""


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


def _open(
    account: Account, guard: Guard | None, *, end_time: float | None = None
) -> tuple[WebClient, jmap.Session, str]:
    """A client for this one call, the session and the mail account's id."""
    client = jmap.client_for(account, guard, end_time=end_time)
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
    if not jmap.ID.fullmatch(text):
        raise MailError(
            f"{value!r} is not a valid mail id; take the id from mail_search or mail_get."
        )
    return text


# --- folders ----------------------------------------------------------------


def _mailbox_call(account_id: str) -> tuple[str, dict[str, Any]]:
    properties = ["id", "name", "parentId", "role"]
    return "Mailbox/get", {"accountId": account_id, "ids": None, "properties": properties}


def _folders(mailboxes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`{id, name, role, path}` per mailbox, sorted by `name`, the full path
    joined with `/`. `path`: id and name of the mailbox and those it is in."""
    by_id = {str(m.get("id")): m for m in mailboxes if isinstance(m.get("id"), str)}
    out: list[dict[str, Any]] = []
    for mailbox_id, mailbox in by_id.items():
        path: list[tuple[str, str]] = []
        current: Mapping[str, Any] | None = mailbox
        seen: set[str] = set()
        while current is not None and len(path) < _MAX_FOLDER_DEPTH:
            path.append((str(current.get("id")), _one_line(str(current.get("name") or ""), 200)))
            seen.add(str(current.get("id")))
            parent = current.get("parentId")
            current = by_id.get(parent) if isinstance(parent, str) else None
            if current is not None and str(current.get("id")) in seen:
                break
        role = mailbox.get("role")
        out.append(
            {
                "id": mailbox_id,
                "name": "/".join(name for _, name in reversed(path)),
                "role": role.lower() if isinstance(role, str) else "",
                "path": path,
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


def _in_trash(folders: Sequence[Mapping[str, Any]], mailbox_id: str) -> bool:
    """Whether the mailbox is the trash or lies in it: the one with the trash
    role, else any called like one. By id, the very one the move then names, so
    no spelling of a folder gets round it."""
    path = next(found["path"] for found in folders if found["id"] == mailbox_id)
    marked = {found["id"] for found in folders if found["role"] == "trash"}
    if marked:
        return any(within in marked for within, _ in path)
    return any(is_trash_name(name) for _, name in path)


def _listed(folders: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The folders as `list_folders` (and IMAP) shows them."""
    return [
        {
            "name": found["name"],
            "special_use": [_SPECIAL_USE[found["role"]]] if found["role"] in _SPECIAL_USE else [],
        }
        for found in folders
    ]


def list_folders(account: Account, *, guard: Guard | None = None) -> list[dict[str, Any]]:
    client, session, account_id = _open(account, guard)
    return _listed(_fetch_folders(client, session, account_id))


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
        if email is None or not jmap.ID.fullmatch(email_id):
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
        raise _Gone(_NOT_FOUND)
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


def _attachment_list(email: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The attachments as `get` (and IMAP) lists them; the id is the
    position, from 1."""
    return [
        {
            "id": str(index),
            "name": _attachment_name(part, index),
            "type": part.get_content_type(),
            "size": _int(part.part.get("size")),
        }
        for index, part in enumerate(_attachment_parts(email), start=1)
    ]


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
        "attachments": _attachment_list(email),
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
    except TooLarge:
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


# --- writing: the parts -----------------------------------------------------


@dataclass(frozen=True)
class _Writer:
    """What one writing call works with: its client and session, the mail
    account, the folders, the identity it sends as (when it sends) and the
    original's raw message (for a reply or forward)."""

    client: WebClient
    session: jmap.Session
    account_id: str
    folders: list[dict[str, Any]]
    identity_id: str = ""
    original: bytes | None = None


def _pointer(value: str) -> str:
    """`value` as one step of a JSON pointer (RFC 6901), for a patch."""
    return value.replace("~", "~0").replace("/", "~1")


def _set_error(arguments: Mapping[str, Any], key: str, item: str) -> str | None:
    """The SetError type for `item` under `key` (`notCreated`, ...), if any."""
    found = arguments.get(key)
    entry = found.get(item) if isinstance(found, dict) else None
    if entry is None:
        return None
    return jmap.error_type(entry.get("type") if isinstance(entry, dict) else None)


def _writer(
    account: Account, guard: Guard | None, *, sending: bool, original_id: str = ""
) -> _Writer:
    """Open the session and, in one request, read the folders, the
    identities (when sending) and the original mail's blob and size (for a
    reply, forward or reply draft), then download the original."""
    client, session, account_id = _open(account, guard)
    calls: list[tuple[str, dict[str, Any]]] = [_mailbox_call(account_id)]
    using = _USING
    if sending:
        if jmap.SUBMISSION not in session.capabilities:
            raise MailError("The JMAP server does not offer sending (submission).")
        if session.account_for(jmap.SUBMISSION) != account_id:
            raise MailError("The JMAP login has no mail account it may send from.")
        using = _SEND_USING
        calls.append(("Identity/get", {"accountId": account_id, "ids": None}))
    if original_id:
        calls.append(
            (
                "Email/get",
                {
                    "accountId": account_id,
                    "ids": [original_id],
                    "properties": ["id", "blobId", "size"],
                },
            )
        )
    answers = jmap.call(client, session, using, calls)
    folders = _folders(_list(_answer(answers, "Mailbox/get")))
    identity_id = ""
    if sending:
        found = jmap.identity_for(_list(_answer(answers, "Identity/get")), account.from_address)
        if found is None:
            raise MailError(jmap.NO_IDENTITY)
        identity_id = found
    original = None
    if original_id:
        emails = [e for e in _list(_answer(answers, "Email/get")) if e.get("id") == original_id]
        if not emails:
            raise MailError(_NOT_FOUND)
        original = _download_original(client, session, account_id, emails[0])
    return _Writer(client, session, account_id, folders, identity_id, original)


def _download_original(
    client: WebClient, session: jmap.Session, account_id: str, email: Mapping[str, Any]
) -> bytes:
    """The mail's raw message, refused above `MAX_MESSAGE_BYTES` by the
    size the server gives and again while reading, as on IMAP."""
    _readable_size(_int(email.get("size")))
    blob_id = email.get("blobId")
    if not isinstance(blob_id, str) or not blob_id:
        raise MailError("The JMAP server gave no content for this mail.")
    failure: MailError | None = None
    raw = b""
    try:
        raw = jmap.download(client, session, account_id, blob_id, max_bytes=MAX_MESSAGE_BYTES)
    except TooLarge:
        failure = MailError(
            f"This mail is too large to read here (more than {_size(MAX_MESSAGE_BYTES)})."
        )
    if failure is not None:
        # Raised outside the handler: no cause and no context.
        raise failure
    return raw


def _original(writer: _Writer) -> bytes:
    if writer.original is None:
        raise MailError(_NOT_FOUND)
    return writer.original


def _drafts(writer: _Writer) -> tuple[str, str] | None:
    """The Drafts folder's id and name, found as on IMAP: by its role, else
    by a common name."""
    name = drafts_folder_of(_listed(writer.folders))
    for found in writer.folders:
        if name is not None and found["name"] == name:
            return str(found["id"]), name
    return None


def _sent(account: Account, writer: _Writer) -> tuple[str, str] | str:
    """Where a sent mail's copy goes: the Sent folder's id and name, or the
    note on why none is kept (empty when the login turned it off). The
    login's `sent_folder`, else the folder found as on IMAP."""
    if account.sent_folder == NO_SENT_COPY:
        return ""
    if account.sent_folder:
        try:
            return _resolve(writer.folders, account.sent_folder), account.sent_folder
        except MailError:
            return (
                f"The folder {account.sent_folder!r} does not exist, so no copy of the "
                "mail was kept. Set sent_folder on the login."
            )
    name = sent_folder_of(_listed(writer.folders))
    if name is None:
        return NO_SENT_FOLDER_NOTE
    return _resolve(writer.folders, name), name


def _import(writer: _Writer, msg: EmailMessage, mailbox_id: str, *, refused: str) -> str:
    """Upload `msg` and keep it in `mailbox_id` as a read draft; its new
    mail id. `refused` is the error when the server will not keep it, its
    `{kind}` replaced by the reason."""
    # RFC 5322 lines end in CRLF; the server stores and sends what it gets.
    data = msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))
    blob_id = jmap.upload(writer.client, writer.session, writer.account_id, data, "message/rfc822")
    spec = {
        "blobId": blob_id,
        "mailboxIds": {mailbox_id: True},
        "keywords": {"$draft": True, "$seen": True},
    }
    answers = jmap.call(
        writer.client,
        writer.session,
        _USING,
        [("Email/import", {"accountId": writer.account_id, "emails": {"m": spec}})],
    )
    result = _answer(answers, "Email/import")
    kind = _set_error(result, "notCreated", "m")
    created = result.get("created")
    entry = created.get("m") if isinstance(created, dict) else None
    email_id = entry.get("id") if isinstance(entry, dict) else None
    if kind is not None or not isinstance(email_id, str) or not jmap.ID.fullmatch(email_id):
        raise MailError(refused.replace("{kind}", kind or "no answer"))
    return email_id


def _refusal(kind: str, account: Account) -> str:
    """Why the server refused a submission, in our words."""
    if kind in ("forbiddenFrom", "forbiddenMailFrom"):
        return f"The JMAP server does not let this login send as {account.from_address} ({kind})."
    if kind in ("invalidRecipients", "noRecipients", "tooManyRecipients"):
        return f"The JMAP server refused the recipients ({kind})."
    return f"The JMAP server refused to send the mail ({kind})."


def _submit(
    account: Account, writer: _Writer, msg: EmailMessage, recipients: Outgoing
) -> dict[str, Any]:
    """Send `msg` to exactly `recipients`, as `mailbox._deliver` does over
    SMTP, and answer as it does."""
    del msg["Bcc"]  # never in what is sent or kept; the envelope carries Bcc
    drafts = _drafts(writer)
    if drafts is None:
        raise MailError(
            "This mailbox has no Drafts folder, which JMAP needs to send a mail. "
            "Create one in the mail program."
        )
    drafts_id, drafts_name = drafts
    sent = _sent(account, writer)
    email_id = _import(
        writer,
        msg,
        drafts_id,
        refused="The JMAP server refused to keep the mail for sending ({kind}). Nothing was sent.",
    )
    envelope = {
        "mailFrom": {"email": account.from_address, "parameters": None},
        "rcptTo": [{"email": address, "parameters": None} for address in _once(recipients)],
    }
    submission: dict[str, Any] = {
        "accountId": writer.account_id,
        "create": {
            "s": {"identityId": writer.identity_id, "emailId": email_id, "envelope": envelope}
        },
    }
    if isinstance(sent, tuple):
        patch: dict[str, Any] = {"keywords/$draft": None}
        if sent[0] != drafts_id:
            patch[f"mailboxIds/{_pointer(drafts_id)}"] = None
            patch[f"mailboxIds/{_pointer(sent[0])}"] = True
        submission["onSuccessUpdateEmail"] = {"#s": patch}
    else:
        submission["onSuccessDestroyEmail"] = ["#s"]
    left = f"It is left in the folder {drafts_name!r}"
    if isinstance(sent, tuple):
        check = f"look in the folder {sent[1]!r} before sending it again."
    else:
        check = "this login keeps no copy of sent mail, so check before sending it again."
    failure: MailError | None = None
    answers: list[tuple[str, dict[str, Any]]] = []
    try:
        answers = jmap.call(
            writer.client, writer.session, _SEND_USING, [("EmailSubmission/set", submission)]
        )
    except MailError as exc:
        failure = MailError(f"The mail may not have been sent: {exc} {left}; {check}")
    if failure is not None:
        # Raised outside the handler: no cause and no context.
        raise failure
    result = _answer(answers, "EmailSubmission/set")
    kind = _set_error(result, "notCreated", "s")
    if kind is not None:
        # A certain refusal: nothing went out, so the staged copy goes too.
        raise MailError(f"{_refusal(kind, account)} Nothing was sent.{_unstage(writer, email_id)}")
    created = result.get("created")
    if not isinstance(created, dict) or "s" not in created:
        raise MailError(
            f"The JMAP server did not confirm sending, so the mail may not have been sent. "
            f"{left}; {check}"
        )
    out: dict[str, Any] = {
        "status": "sent",
        "message_id": str(msg["Message-ID"]),
        "recipients": len(recipients.everyone),
    }
    moved = next((args for name, args in answers if name == "Email/set"), {})
    notes: list[str] = []
    if isinstance(sent, tuple):
        updated = moved.get("updated")
        if isinstance(updated, dict) and email_id in updated:
            out["sent_folder"] = sent[1]
            if recipients.bcc:
                notes.append("On JMAP the copy in Sent does not name the Bcc recipients.")
        else:
            notes.append(
                f"The mail was sent, but it could not be moved to {sent[1]!r}; "
                f"it is still in {drafts_name!r}."
            )
    else:
        destroyed = moved.get("destroyed")
        removed = isinstance(destroyed, list) and email_id in destroyed
        if not sent:  # sent_folder "-": no copy wanted
            if not removed:
                notes.append(
                    f"The mail was sent; this login keeps no copy, but the one in "
                    f"{drafts_name!r} could not be removed."
                )
        else:
            notes.append(sent)
            if not removed:
                notes.append(f"Its copy in {drafts_name!r} could not be removed, though.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _once(recipients: Outgoing) -> list[str]:
    """Each recipient address once (compared without case), in order: the
    envelope names a mailbox once, however often the headers do."""
    seen: set[str] = set()
    out: list[str] = []
    for address in recipients.everyone:
        if address.lower() not in seen:
            seen.add(address.lower())
            out.append(address)
    return out


def _unstage(writer: _Writer, email_id: str) -> str:
    """Remove the mail imported for a send the server refused, best effort;
    "" when it is gone, else where it was left, for the error."""
    try:
        _change(
            writer.client,
            writer.session,
            writer.account_id,
            email_id,
            {"destroy": [email_id]},
            "The server refused to delete the mail.",
        )
    except Exception:
        drafts = _drafts(writer)
        where = drafts[1] if drafts else "Drafts"
        return f" Its unsent copy is left in the folder {where!r}."
    return ""


def _change(
    client: WebClient,
    session: jmap.Session,
    account_id: str,
    mail_id: str,
    arguments: dict[str, Any],
    refused: str,
) -> None:
    """One `Email/set` on `mail_id`: an update patch or a destroy. A mail
    that is not there is the IMAP "not found"; anything else `refused`."""
    answers = jmap.call(
        client, session, _USING, [("Email/set", {"accountId": account_id, **arguments})]
    )
    result = _answer(answers, "Email/set")
    if "destroy" in arguments:
        done, failed = result.get("destroyed"), "notDestroyed"
    else:
        done, failed = result.get("updated"), "notUpdated"
    if isinstance(done, list | dict) and mail_id in done:
        return
    if _set_error(result, failed, mail_id) == "notFound":
        raise MailError(_NOT_FOUND)
    raise MailError(refused)


def _mark_answered(writer: _Writer, mail_id: str) -> str:
    """Mark the answered mail `$answered` and `$seen`, as on IMAP; the reply
    is already out, so a failure is a note, never an error."""
    try:
        _change(
            writer.client,
            writer.session,
            writer.account_id,
            mail_id,
            {"update": {mail_id: {"keywords/$answered": True, "keywords/$seen": True}}},
            "The server refused to change the mail's flags.",
        )
    except Exception:
        return _NOT_MARKED_NOTE
    return ""


# --- writing: the tools -----------------------------------------------------


def send(
    account: Account,
    *,
    to: Sequence[str],
    subject: str,
    body: str,
    cc: Sequence[str] | None = None,
    bcc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    recipients = _recipients(to, cc, bcc)
    files = _attachment_data(attachments)
    msg = _new_message(account, recipients, subject, body)
    _attach(msg, files)
    return _submit(account, _writer(account, guard, sending=True), msg, recipients)


def reply(
    account: Account,
    mail_id: str,
    *,
    body: str,
    reply_all: bool = False,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Answer a mail as `mailbox.reply` does, then mark it answered and read."""
    mail_id = _mail_id(mail_id)
    writer = _writer(account, guard, sending=True, original_id=mail_id)
    msg, recipients, note = _reply_from_raw(
        account, _original(writer), body=body, reply_all=reply_all, attachments=attachments
    )
    result = _submit(account, writer, msg, recipients)
    marked = _mark_answered(writer, mail_id)
    if marked:
        note = " ".join(n for n in (note, marked) if n)
    if note:
        result["note"] = " ".join(n for n in (note, result.get("note")) if n)
    return result


def forward(
    account: Account,
    mail_id: str,
    *,
    to: Sequence[str],
    body: str = "",
    cc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Send a mail on, attached whole, as `mailbox.forward` does."""
    recipients = _recipients(to, cc, None)
    files = _attachment_data(attachments)
    mail_id = _mail_id(mail_id)
    writer = _writer(account, guard, sending=True, original_id=mail_id)
    msg = _forward_message(account, _original(writer), recipients, body, files)
    return _submit(account, writer, msg, recipients)


def draft(
    account: Account,
    *,
    body: str,
    reply_to: str = "",
    reply_all: bool = False,
    to: Sequence[str] | None = None,
    subject: str = "",
    cc: Sequence[str] | None = None,
    bcc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Keep a mail as a draft in the Drafts folder, as `mailbox.draft`
    does: `$draft` and `$seen`, its Bcc kept, nothing sent, never another
    folder."""
    reply_id = _mail_id(reply_to) if reply_to else ""

    def build(original: bytes | None) -> tuple[EmailMessage, Outgoing, str]:
        return _draft_message(
            account,
            original,
            body=body,
            reply_all=reply_all,
            to=to,
            subject=subject,
            cc=cc,
            bcc=bcc,
            attachments=attachments,
        )

    # A new draft is checked before any request, as on IMAP.
    built = None if reply_id else build(None)
    writer = _writer(account, guard, sending=False, original_id=reply_id)
    msg, recipients, note = built or build(writer.original)
    drafts = _drafts(writer)
    if drafts is None:
        raise MailError(NO_DRAFTS_FOLDER)
    _import(
        writer,
        msg,
        drafts[0],
        refused=f"The server refused to keep the draft in {drafts[1]!r} ({{kind}}).",
    )
    return _draft_result(msg, recipients, drafts[1], note)


def move(
    account: Account, mail_id: str, folder: str, *, guard: Guard | None = None
) -> dict[str, Any]:
    """Put the mail in `folder` and no other (JMAP keeps its id)."""
    # Unlike IMAP, a JMAP mail may be in several mailboxes at once (labels,
    # as on Fastmail): replacing `mailboxIds` takes it out of all of them,
    # which is what "move" means on IMAP, where a mail is in one folder.
    mail_id = _mail_id(mail_id)
    client, session, account_id = _open(account, guard)
    folders = _fetch_folders(client, session, account_id)
    target = _resolve(folders, folder)
    if _in_trash(folders, target):
        raise MailError(TRASH_REFUSED)
    _change(
        client,
        session,
        account_id,
        mail_id,
        {"update": {mail_id: {"mailboxIds": {target: True}}}},
        "The server refused to move the mail.",
    )
    return {"status": "moved", "folder": folder, "id": mail_id}


def mark_read(
    account: Account, mail_id: str, read: bool = True, *, guard: Guard | None = None
) -> dict[str, Any]:
    mail_id = _mail_id(mail_id)
    client, session, account_id = _open(account, guard)
    _change(
        client,
        session,
        account_id,
        mail_id,
        {"update": {mail_id: {"keywords/$seen": True if read else None}}},
        "The server refused to change the mail's flags.",
    )
    return {"status": "marked read" if read else "marked unread", "id": mail_id}


def delete(account: Account, mail_id: str, *, guard: Guard | None = None) -> dict[str, Any]:
    """Delete the mail for good (`Email/set destroy`), as IMAP's UID EXPUNGE."""
    # A JMAP mail in several mailboxes is gone from all of them, where the
    # IMAP tool expunges the one copy in the id's folder. The id names the
    # mail, not a folder copy, so "for good" means everywhere (to be
    # documented with the user docs).
    mail_id = _mail_id(mail_id)
    client, session, account_id = _open(account, guard)
    _change(
        client,
        session,
        account_id,
        mail_id,
        {"destroy": [mail_id]},
        "The server refused to delete the mail.",
    )
    return {"status": "deleted", "id": mail_id}


# --- the new-mail trigger ---------------------------------------------------
#
# `mail.received` on a JMAP login (`events/source.py` picks this `poll` for
# it). The cursor is the Email state plus a queue of new mail ids not yet
# handed on:
#
#     {"jmap": 1, "account": <accountId>, "mailbox": <mailboxId>,
#      "state": <Email state>, "queue": [<emailId>, ...]}
#
# While the queue is empty, `Email/changes` since that state lists what was
# created; the mails among them that are in the watched mailbox join the
# queue, oldest first. Then up to `limit` of the queue are read and turned
# into events by the very code IMAP uses (`mailbox._safe_event`): loop
# protection, the summary, the payload and the trigger's filters are the
# same, and so is the time budget (`mailbox._out_of_time`).
#
# Known difference from IMAP: only mail *created* in the watched mailbox
# starts a run. Mail moved there later (by a person or a client-side rule)
# shows up in `Email/changes` as updated, not created, and starts nothing;
# on IMAP it gets a new UID and does. Telling a move from a flag change
# would need the mailbox's own `Email/queryChanges`, which servers may not
# offer for it.

#: The most new mail ids a JMAP cursor keeps waiting; more found at once
#: are dropped, and the poll says so.
POLL_QUEUE_CAP = 500
#: How many changes one `Email/changes` call asks for.
POLL_MAX_CHANGES = 256
#: The longest Email state a cursor keeps (the server's opaque string).
_MAX_STATE = 1_000
_CANNOT_CALCULATE = "the server could not list changes; mail in between was not handed on"
#: A header field name (RFC 5322 §3.6.8): printable ASCII but ":".
_HEADER_NAME = re.compile(r"[!-9;-~]{1,200}")
#: A line break inside a raw header value that does not fold it.
_BARE_BREAK = re.compile(r"\r?\n(?![ \t])|\r(?!\n)")
#: How long past its budget a poll's last request may still run. The budget
#: and this margin stay under the 60 seconds core gives a poll
#: (`oc8.events.sources.POLL_TIMEOUT_SECONDS`).
POLL_REQUEST_MARGIN_SECONDS = 15.0
# One page of changes must fit in the queue.
assert POLL_MAX_CHANGES <= POLL_QUEUE_CAP


def poll(
    account: Account,
    folder: str,
    cursor: Mapping[str, Any] | None,
    limit: int,
    guard: Guard | None = None,
    skipped: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """`(next_cursor, events)` for the new mail in `folder`, at most `limit`,
    oldest first; each event is `{delivery_id, payload, summary}` as on IMAP
    (`mailbox.poll`). A cursor of None, one of IMAP or POP3, or one for
    another account or mailbox only records the current Email state.

    The delivery id is the JMAP `Email` id. A mail confirmed gone before it
    is read (not found, no longer in the folder, its content 404) is passed
    over; any other failure fails the poll, so the cursor stays where it was
    and the next poll tries the same mail again. No request of the poll runs
    past its budget plus `POLL_REQUEST_MARGIN_SECONDS`.

    When the server cannot list the changes since the stored state
    (`cannotCalculateChanges`), the poll starts again from the current state
    without handing on the mail in between, and says so in `skipped` and
    the log."""
    deadline = time.monotonic() + _mailbox.POLL_BUDGET_SECONDS
    starved = isinstance(cursor, Mapping) and cursor.get("starved") is True
    client, session, account_id = _open(
        account, guard, end_time=deadline + POLL_REQUEST_MARGIN_SECONDS
    )
    folders = _fetch_folders(client, session, account_id)
    mailbox_id = _resolve(folders, folder or "INBOX")
    folder_name = next(str(f["name"]) for f in folders if f["id"] == mailbox_id)
    position = _position(cursor, account_id, mailbox_id)
    if position is None:
        state = _email_state(client, session, account_id)
        return _poll_cursor(account_id, mailbox_id, state, []), []
    state, queue = position
    if not queue:
        state, queue = _new_mail(client, session, account_id, mailbox_id, state, deadline, skipped)
    events: list[dict[str, Any]] = []
    count = 0
    batch = queue[:limit]
    found: dict[str, dict[str, Any]] | None = None
    for email_id in batch:
        if _mailbox._out_of_time(deadline, count, starved):
            break
        if found is None:
            found = _poll_details(client, session, account_id, batch)
        details = found.get(email_id)
        fetched: _mailbox.Fetched | None = None
        if details is None:
            _passed_over(email_id, "notFound")
        elif not _in_mailbox(details, mailbox_id):
            _passed_over(email_id, "no longer in the folder")
        else:
            fetched = _event_mail(client, session, account_id, details, folder_name)
        if fetched is not None and (event := _mailbox._safe_event(fetched, account, skipped)):
            events.append(event)
        count += 1
    next_cursor = _poll_cursor(account_id, mailbox_id, state, queue[count:])
    if queue and count == 0:
        next_cursor["starved"] = True
    return next_cursor, events


def _poll_cursor(account_id: str, mailbox_id: str, state: str, queue: list[str]) -> dict[str, Any]:
    return {
        "jmap": 1,
        "account": account_id,
        "mailbox": mailbox_id,
        "state": state,
        "queue": list(queue),
    }


def _position(
    cursor: Mapping[str, Any] | None, account_id: str, mailbox_id: str
) -> tuple[str, list[str]] | None:
    """The stored `(state, queue)`, when `cursor` is a JMAP cursor for this
    account and mailbox; None for anything else."""
    if not isinstance(cursor, Mapping):
        return None
    version = cursor.get("jmap")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        return None
    if cursor.get("account") != account_id or cursor.get("mailbox") != mailbox_id:
        return None
    state, queue = cursor.get("state"), cursor.get("queue")
    if not isinstance(state, str) or not state or len(state) > _MAX_STATE:
        return None
    if not isinstance(queue, list):
        return None
    ids = [i for i in queue if isinstance(i, str) and jmap.ID.fullmatch(i)]
    return state, ids[:POLL_QUEUE_CAP]


def _state_of(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value or len(value) > _MAX_STATE:
        raise MailError("The JMAP server gave no valid state for its mail.")
    return value


def _email_state(client: WebClient, session: jmap.Session, account_id: str) -> str:
    """The mailbox's current Email state (an `Email/get` of no mail)."""
    call = ("Email/get", {"accountId": account_id, "ids": [], "properties": ["id"]})
    answers = jmap.call(client, session, _USING, [call])
    return _state_of(_answer(answers, "Email/get"), "state")


def _new_mail(
    client: WebClient,
    session: jmap.Session,
    account_id: str,
    mailbox_id: str,
    state: str,
    deadline: float,
    skipped: list[str] | None,
) -> tuple[str, list[str]]:
    """`(state, queue)` after reading `Email/changes` since `state`, page by
    page, until a page brings new mail for the queue, the server has no
    more changes, or the time is up (one page is always read)."""
    queue: list[str] = []
    while True:
        call = (
            "Email/changes",
            {"accountId": account_id, "sinceState": state, "maxChanges": POLL_MAX_CHANGES},
        )
        try:
            answers = jmap.call(client, session, _USING, [call])
        except jmap.MethodError as exc:
            if exc.kind != "cannotCalculateChanges":
                raise
            # Not from `exc`: the poll goes on from the current state.
            logger.warning(
                "mail.received over JMAP: the server could not list the changes since the "
                "last poll; starting again from its current state, so mail in between "
                "was not handed on"
            )
            if skipped is not None:
                skipped.append(_CANNOT_CALCULATE)
            return _email_state(client, session, account_id), []
        changes = _answer(answers, "Email/changes")
        new_state = _state_of(changes, "newState")
        created = changes.get("created")
        ids = (
            [i for i in created if isinstance(i, str) and jmap.ID.fullmatch(i)]
            if isinstance(created, list)
            else []
        )
        queue += _arrived(client, session, account_id, mailbox_id, ids)
        more = changes.get("hasMoreChanges") is True and new_state != state
        state = new_state
        if queue or not more or time.monotonic() >= deadline:
            break
    if len(queue) > POLL_QUEUE_CAP:
        dropped = len(queue) - POLL_QUEUE_CAP
        queue = queue[:POLL_QUEUE_CAP]
        if skipped is not None:
            skipped.append(
                f"{dropped} new mails were not handed on: more than {POLL_QUEUE_CAP} were waiting"
            )
    return state, queue


def _received(email: Mapping[str, Any]) -> float:
    value = email.get("receivedAt")
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (ValueError, TypeError, OverflowError):
        return float("inf")


def _arrived(
    client: WebClient,
    session: jmap.Session,
    account_id: str,
    mailbox_id: str,
    created: list[str],
) -> list[str]:
    """Of the `created` mails, those now in the watched mailbox, oldest
    first (by `receivedAt`, then in the server's order)."""
    if not created:
        return []
    call = (
        "Email/get",
        {"accountId": account_id, "ids": created, "properties": ["id", "mailboxIds", "receivedAt"]},
    )
    answers = jmap.call(client, session, _USING, [call])
    by_id = {e.get("id"): e for e in _list(_answer(answers, "Email/get"))}
    found: list[tuple[float, int, str]] = []
    for index, email_id in enumerate(dict.fromkeys(created)):
        email = by_id.get(email_id)
        if email is not None and _in_mailbox(email, mailbox_id):
            found.append((_received(email), index, email_id))
    return [email_id for _, _, email_id in sorted(found)]


def _in_mailbox(email: Mapping[str, Any], mailbox_id: str) -> bool:
    boxes = email.get("mailboxIds")
    return isinstance(boxes, dict) and boxes.get(mailbox_id) is True


def _passed_over(email_id: str, why: str) -> None:
    # The id and our own word for why only; nothing the mail says.
    logger.warning("mail %s was passed over by the JMAP poll (%s)", email_id, why)


def _poll_details(
    client: WebClient, session: jmap.Session, account_id: str, ids: list[str]
) -> dict[str, dict[str, Any]]:
    """`id -> {id, blobId, size, mailboxIds, attachments}` for the queued
    mails the server still has."""
    call = (
        "Email/get",
        {
            "accountId": account_id,
            "ids": ids,
            "properties": ["id", "blobId", "size", "mailboxIds", "attachments"],
            "bodyProperties": _PART_PROPERTIES,
        },
    )
    answers = jmap.call(client, session, _USING, [call])
    return {
        str(e["id"]): e
        for e in _list(_answer(answers, "Email/get"))
        if isinstance(e.get("id"), str) and e["id"] in ids
    }


def _header_block(headers: Any) -> bytes:
    """A JMAP `headers` list (raw values, RFC 8621 §4.1.3) as the header
    block of a message. A line break that does not fold a value is made a
    space, so no value can add a field or end the block early; a field with
    a name that is not one is left out."""
    lines: list[str] = []
    for field in headers if isinstance(headers, list) else []:
        if not isinstance(field, dict):
            continue
        name, value = field.get("name"), field.get("value")
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            continue
        if not isinstance(value, str):
            continue
        lines.append(f"{name}:{_BARE_BREAK.sub(' ', value)}")
    if not lines:
        return b""
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "replace")


def _event_mail(
    client: WebClient,
    session: jmap.Session,
    account_id: str,
    details: Mapping[str, Any],
    folder_name: str,
) -> _mailbox.Fetched | None:
    """One new mail, read for its event as on IMAP (`_imap_event_mail`):
    the whole message when it fits in MAX_EVENT_FETCH_BYTES, else its
    headers, the start of its text and its attachments. The attachments are
    always the server's own list (`details`), so their ids are the ones
    `get_attachment` takes. None only when the mail is confirmed gone; any
    other failure is raised, so the poll fails and the mail is tried again."""
    email_id = str(details["id"])
    size = _int(details.get("size"))
    cap = _mailbox.MAX_EVENT_FETCH_BYTES
    blob_id = details.get("blobId")
    if size <= cap and isinstance(blob_id, str) and blob_id:
        larger = False
        try:
            raw = jmap.download(client, session, account_id, blob_id, max_bytes=cap)
        except jmap.BlobNotFound as exc:
            _passed_over(email_id, type(exc).__name__)
            return None
        except TooLarge:
            larger = True  # than the server said: read by its headers
        if not larger:
            return _mailbox.Fetched(
                email_id,
                folder_name,
                raw,
                size or len(raw),
                complete=True,
                listed=_attachment_list(details),
            )
    try:
        email, _ = _email(
            client,
            session,
            account_id,
            email_id,
            ["id", "headers", "size", "textBody", "htmlBody", "bodyValues", "attachments"],
            {
                "fetchTextBodyValues": True,
                "fetchHTMLBodyValues": True,
                "maxBodyValueBytes": MAX_DECODE_BYTES,
            },
        )
    except _Gone as exc:
        _passed_over(email_id, type(exc).__name__)
        return None
    head = _header_block(email.get("headers"))
    if not head:
        _passed_over(email_id, "no headers")
        return None
    return _mailbox.Fetched(
        email_id,
        folder_name,
        head,
        size or _int(email.get("size")),
        complete=False,
        text=_body_text(email),
        listed=_attachment_list(email),
    )
