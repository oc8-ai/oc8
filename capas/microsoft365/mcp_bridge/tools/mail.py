"""Outlook Mail tools (design doc §4.2). Each handler returns plain JSON-
serializable data -- the MCP server layer (`__main__.py`, Task 13) wraps it
into the SDK's own `types.TextContent`, not this module's job.

Every path is built by `_user.user_base`: `/users/{id}/...` for an app-only
token, `/me/...` for a person's own. `_user.py` says why.

Bodies are text unless a call asks for `html`; an HTML body is cut down to an
allow-list first (`mail_html.sanitize_html`). The mailbox signature
(`MAIL_SIGNATURE`, the setup's `signature_html` field) is appended once to
every new mail, reply and forward these tools write.

Reply-all and sending a stored draft reach people no other argument names, so
both take `recipients`: every address the mail goes to, checked against what
Graph would send it to. The approval card shows the call's arguments, so a
mismatch is refused before anything leaves.
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any
from urllib.parse import quote

from mcp.types import Tool

from .. import graph
from .._user import USER_ID_PROPERTY, user_base
from ..files import ATTACHMENTS_SCHEMA, FileContent, attachment_files
from ..mail_html import (
    html_to_text,
    image_sources,
    looks_like_html,
    sanitize_html,
    text_to_html,
)

#: Set by the core from the setup form's `signature_html` field. HTML or text;
#: the form is one line, so a line break is written as `\n`.
SIGNATURE_ENV = "MAIL_SIGNATURE"

#: What a listing returns per message: enough to choose one, not its body.
_LIGHT_FIELDS = (
    "id,subject,from,receivedDateTime,isRead,hasAttachments,conversationId,categories,bodyPreview"
)
#: A listing for a survey of many messages: who, what and when, no preview.
_COMPACT_FIELDS = "id,subject,from,receivedDateTime,isRead,hasAttachments,categories"
#: At most this many per `mail_list_messages` call (compact, it stays small).
_LIST_MAX = 200
_FOLDER_FIELDS = "id,displayName,parentFolderId,childFolderCount,totalItemCount,unreadItemCount"
#: One message, read whole.
_MESSAGE_FIELDS = (
    "id,subject,from,sender,replyTo,toRecipients,ccRecipients,bccRecipients,"
    "receivedDateTime,sentDateTime,isRead,isDraft,importance,flag,categories,"
    "hasAttachments,conversationId,webLink,body"
)
_IMPORTANCE = ("low", "normal", "high")
_FLAG_STATUS = ("flagged", "complete", "notFlagged")
_ORDER = ("receivedDateTime desc", "receivedDateTime asc")
#: Graph refuses `$orderby` on a property its `$filter` does not start with;
#: this clause holds for every message and puts receivedDateTime first.
_ANY_TIME = "receivedDateTime ge 1900-01-01T00:00:00Z"
_BODY_OPEN = re.compile(r"<body(\s[^>]*)?>", re.IGNORECASE)


def _segment(value: object, label: str) -> str:
    """A Graph id as one path segment, whatever characters it carries."""
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"`{label}` is required.")
    return quote(value, safe="")


def _graph_attachments(args: dict[str, Any]) -> list[dict[str, Any]]:
    """The run files to attach, as Graph's inline fileAttachments."""
    return [
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name,
            "contentType": mime,
            "contentBytes": base64.b64encode(data).decode(),
        }
        for name, mime, data in attachment_files(args.get("attachments"))
    ]


def _bool(args: dict[str, Any], key: str) -> bool | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise RuntimeError(f"`{key}` must be true or false.")


def _top(value: object, default: int, cap: int) -> int:
    try:
        number = int(str(value)) if value not in (None, "") else default
    except ValueError:
        number = default
    return max(1, min(number, cap))


def _odata(value: str) -> str:
    """A string literal inside a `$filter`."""
    return "'" + value.replace("'", "''") + "'"


def _instant(value: object, label: str) -> datetime:
    """An ISO 8601 date or time, in UTC (no zone means UTC)."""
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"`{label}` must be an ISO 8601 date or time.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError(
            f"`{label}` must be an ISO 8601 date or time, e.g. 2026-12-01T08:00:00Z."
        ) from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


# --- recipients ------------------------------------------------------------


def _recipients(value: object, label: str) -> list[dict[str, Any]]:
    """Addresses (`a@x.com` or `Ann <a@x.com>`) as Graph recipients."""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list):
        raise RuntimeError(f"`{label}` must be a list of email addresses.")
    found: list[dict[str, Any]] = []
    for item in items:
        name, address = parseaddr(item.strip()) if isinstance(item, str) else ("", "")
        if "@" not in address:
            raise RuntimeError(f"`{label}` holds something that is not an email address: {item!r}")
        entry: dict[str, str] = {"address": address}
        if name:
            entry["name"] = name
        found.append({"emailAddress": entry})
    return found


def _extras(args: dict[str, Any]) -> dict[str, Any]:
    """cc, bcc and importance, as message properties, when given."""
    extras: dict[str, Any] = {}
    for key, prop in (("cc", "ccRecipients"), ("bcc", "bccRecipients")):
        listed = _recipients(args.get(key), key)
        if listed:
            extras[prop] = listed
    importance = args.get("importance")
    if importance not in (None, ""):
        if importance not in _IMPORTANCE:
            raise RuntimeError("`importance` must be low, normal or high.")
        extras["importance"] = importance
    return extras


def _addresses(recipients: list[dict[str, Any]]) -> set[str]:
    return {
        str(r["emailAddress"]["address"]).casefold()
        for r in recipients
        if isinstance(r, dict)
        and isinstance(r.get("emailAddress"), dict)
        and r["emailAddress"].get("address")
    }


def _declared(args: dict[str, Any]) -> set[str]:
    value = args.get("recipients")
    if not isinstance(value, list):
        raise RuntimeError(
            "`recipients` is required: every address the mail goes to (to, cc and bcc)."
        )
    return _addresses(_recipients(value, "recipients"))


def _check_recipients(message: dict[str, Any], declared: set[str], what: str) -> None:
    """Refuse when Graph would send `message` to anyone `recipients` did not
    name, or not to someone it did."""
    actual: set[str] = set()
    for prop in ("toRecipients", "ccRecipients", "bccRecipients"):
        listed = message.get(prop)
        if isinstance(listed, list):
            actual |= _addresses(listed)
    if actual != declared:
        raise RuntimeError(
            f"Nothing was sent: {what} goes to {', '.join(sorted(actual)) or 'nobody'}, "
            f"but `recipients` named {', '.join(sorted(declared)) or 'nobody'}. Call again "
            "with `recipients` set to exactly these addresses, so the approval shows "
            "everyone it reaches."
        )


# --- bodies and the signature ----------------------------------------------


def _signature() -> str:
    return os.environ.get(SIGNATURE_ENV, "").replace("\\n", "\n").strip()


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _ends_with_signature(text: str, signature_text: str) -> bool:
    """Whether `text` already ends with the signature. A signature without
    text (an image only) never counts as present."""
    wanted = _plain(signature_text)
    return bool(wanted) and _plain(text).endswith(wanted)


def _signature_text(signature: str) -> str:
    return html_to_text(signature) if looks_like_html(signature) else signature


def _signed_text(content: str) -> str:
    """`content` with the signature at the end, unless it already ends with it."""
    signature = _signature()
    if not signature:
        return content
    text = _signature_text(signature)
    if not text.strip() or _ends_with_signature(content, text):
        return content
    return f"{content.rstrip()}\n\n{text}" if content.strip() else text


def _signed_html(content: str) -> str:
    signature = _signature()
    if not signature:
        return content
    if _ends_with_signature(html_to_text(content), _signature_text(signature)):
        return content
    # The operator wrote it, so its own images (a logo) may stay.
    rendered = (
        sanitize_html(signature, image_sources(signature))
        if looks_like_html(signature)
        else text_to_html(signature)
    )
    return f"{content}<br><div>{rendered}</div>"


def _body(args: dict[str, Any]) -> dict[str, str]:
    content = str(args.get("body") or "")
    if _bool(args, "html"):
        return {"contentType": "HTML", "content": _signed_html(sanitize_html(content))}
    return {"contentType": "Text", "content": _signed_text(content)}


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _light_draft(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": message.get("id"),
        "subject": message.get("subject"),
        "webLink": message.get("webLink"),
        "status": "draft",
    }


# --- reading -----------------------------------------------------------------


async def mail_search(args: dict[str, Any]) -> Any:
    base = user_base(args)
    result = await graph.get(
        f"{base}/messages",
        params={"$search": f'"{args["query"]}"', "$select": _LIGHT_FIELDS},
    )
    return result.get("value", [])


async def mail_get(args: dict[str, Any]) -> Any:
    form = args.get("format") or "text"
    if form not in ("text", "html"):
        raise RuntimeError('`format` must be "text" or "html".')
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    found = await graph.get(f"{base}/messages/{message}", params={"$select": _MESSAGE_FIELDS})
    body = found.get("body")
    if (
        form == "text"
        and isinstance(body, dict)
        and str(body.get("contentType", "")).lower() == "html"
    ):
        # A draft shows its link targets and images too: that text is what
        # mail_send_draft is confirmed with.
        targets = found.get("isDraft") is True
        found["body"] = {
            "contentType": "text",
            "content": html_to_text(str(body.get("content") or ""), targets=targets),
        }
    if found.get("isDraft") is True:
        # What mail_send_draft is confirmed with, ready to copy.
        found["attachments"] = await _attachment_entries(base, message)
    return found


def _attachment_entry(name: object, size: object) -> str:
    label = " ".join(str(name or "").split())
    return f"{label} ({size if isinstance(size, int) else 0} bytes)"


#: How many pages of attachments are read before giving up: a message with
#: more is refused rather than bound by only part of its list.
_ATTACHMENT_PAGES = 10


async def _attachment_entries(base: str, message: str) -> list[str]:
    """A message's attachments as `name (size bytes)`, sorted: every page of
    them, following `@odata.nextLink`, so none is left out of the binding."""
    page = await graph.get(
        f"{base}/messages/{message}/attachments", params={"$select": "name,size"}
    )
    items = [item for item in page.get("value", []) if isinstance(item, dict)]
    pages = 1
    while (link := page.get("@odata.nextLink")) is not None:
        if not isinstance(link, str) or not link.startswith(graph.API + "/"):
            raise RuntimeError(
                "Microsoft Graph named the next page of attachments somewhere unexpected, "
                "so the whole list could not be read. Nothing was sent."
            )
        if pages >= _ATTACHMENT_PAGES:
            raise RuntimeError(
                f"This message has more attachments than {_ATTACHMENT_PAGES} pages hold, "
                "so the whole list could not be read. Nothing was sent."
            )
        page = await graph.get(link.removeprefix(graph.API))
        items += [item for item in page.get("value", []) if isinstance(item, dict)]
        pages += 1
    return sorted(_attachment_entry(item.get("name"), item.get("size")) for item in items)


def _filters(given: object) -> list[str]:
    if given in (None, ""):
        return []
    if not isinstance(given, dict):
        raise RuntimeError("`filter` must be an object.")
    clauses: list[str] = []
    if given.get("since") not in (None, ""):
        since = _instant(given["since"], "filter.since")
        clauses.append(f"receivedDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    sender = given.get("from")
    if sender not in (None, ""):
        if not isinstance(sender, str):
            raise RuntimeError("`filter.from` must be an email address.")
        clauses.append(f"from/emailAddress/address eq {_odata(sender.strip())}")
    unread = _bool(given, "unread")
    if unread is not None:
        clauses.append(f"isRead eq {'false' if unread else 'true'}")
    attached = _bool(given, "hasAttachments")
    if attached is not None:
        clauses.append(f"hasAttachments eq {'true' if attached else 'false'}")
    flagged = _bool(given, "flagged")
    if flagged is not None:
        clauses.append(f"flag/flagStatus {'eq' if flagged else 'ne'} 'flagged'")
    return clauses


def _skip(value: object) -> int:
    """How many messages a page leaves out: 0 or more."""
    if value in (None, ""):
        return 0
    try:
        number = int(str(value))
    except ValueError:
        number = -1
    if number < 0:
        raise RuntimeError("`skip` must be a whole number, 0 or more.")
    return number


async def mail_list_messages(args: dict[str, Any]) -> Any:
    folder = _segment(str(args.get("folder") or "inbox"), "folder")
    order = args.get("orderby") or _ORDER[0]
    if order not in _ORDER:
        raise RuntimeError('`orderby` must be "receivedDateTime desc" or "receivedDateTime asc".')
    clauses = _filters(args.get("filter"))
    skip = _skip(args.get("skip"))
    compact = bool(_bool(args, "compact"))
    base = user_base(args)
    params = {
        "$select": _COMPACT_FIELDS if compact else _LIGHT_FIELDS,
        "$top": str(_top(args.get("top"), 25, _LIST_MAX)),
        "$orderby": order,
    }
    if skip:
        params["$skip"] = str(skip)
    if clauses:
        if not clauses[0].startswith("receivedDateTime "):
            clauses.insert(0, _ANY_TIME)
        params["$filter"] = " and ".join(clauses)
    result = await graph.get(f"{base}/mailFolders/{folder}/messages", params=params)
    return result.get("value", [])


async def mail_get_thread(args: dict[str, Any]) -> Any:
    conversation = args.get("conversationId")
    if not conversation and not args.get("messageId"):
        raise RuntimeError("`conversationId` or `messageId` is required.")
    base = user_base(args)
    if not conversation:
        message = _segment(args.get("messageId"), "messageId")
        found = await graph.get(
            f"{base}/messages/{message}", params={"$select": "id,conversationId"}
        )
        conversation = found.get("conversationId")
        if not conversation:
            raise RuntimeError("Microsoft Graph named no conversation for this message.")
    result = await graph.get(
        f"{base}/messages",
        params={
            "$filter": f"{_ANY_TIME} and conversationId eq {_odata(str(conversation))}",
            # The latest ones, should the thread be longer than `top`.
            "$orderby": "receivedDateTime desc",
            "$top": str(_top(args.get("top"), 25, 25)),
            # isDraft and sentDateTime: a draft in the thread is no answer.
            # flag: whether a follow-up flag is still open, and until when.
            # webLink: the message to open, e.g. from a reminder.
            "$select": f"{_LIGHT_FIELDS},uniqueBody,isDraft,sentDateTime,flag,webLink",
        },
        headers={"Prefer": 'outlook.body-content-type="text"'},
    )
    messages = [m for m in result.get("value", []) if isinstance(m, dict)]
    for item in messages:
        unique = item.get("uniqueBody")
        if isinstance(unique, dict):
            content = str(unique.get("content") or "")
            html = str(unique.get("contentType", "")).lower() == "html"
            item["uniqueBody"] = html_to_text(content) if html else content.strip()
    return sorted(messages, key=lambda m: str(m.get("receivedDateTime") or ""))


# --- writing -----------------------------------------------------------------


async def mail_send(args: dict[str, Any]) -> Any:
    files = _graph_attachments(args)
    extras = _extras(args)
    base = user_base(args)
    message: dict[str, Any] = {
        "subject": args["subject"],
        "body": _body(args),
        "toRecipients": _recipients(args["to"], "to"),
        **extras,
    }
    if files:
        message["attachments"] = files
    await graph.post(f"{base}/sendMail", {"message": message})
    return {"status": "sent"}


async def _discard(base: str, draft: str) -> None:
    """Remove a reply draft that was not sent; a failure here is not news."""
    try:
        await graph.delete(f"{base}/messages/{draft}")
    except Exception:  # the original error is the one to report
        pass


def _into_body(quoted: str, mine: str) -> str:
    """`mine` at the top of the quoted draft's body."""
    opened = _BODY_OPEN.search(quoted)
    if opened is None:
        return f"{mine}<br>{quoted}"
    return f"{quoted[: opened.end()]}{mine}<br>{quoted[opened.end() :]}"


async def _finish_reply_draft(
    base: str,
    draft: dict[str, Any],
    draft_id: str,
    args: dict[str, Any],
    changes: dict[str, Any],
    files: list[dict[str, Any]],
) -> None:
    """Finish a reply draft Graph created (it holds the quoted original),
    without sending it. The agent's part goes at the top of the body: text
    escaped, HTML sanitised; the only remote images it may show are the
    quoted original's own, which Graph wrote into the draft, not the agent."""
    patch = dict(changes)
    written = _written_body(draft, str(args.get("body") or ""), html=bool(_bool(args, "html")))
    if written is not None:
        patch["body"] = written
    if patch:
        await graph.patch(f"{base}/messages/{draft_id}", patch)
    for file in files:
        await graph.post(f"{base}/messages/{draft_id}/attachments", file)


def _written_body(draft: dict[str, Any], content: str, *, html: bool) -> dict[str, str] | None:
    """The draft's body with the agent's part on top, signed; None when there
    is nothing to add. Never sent as Graph's `comment`: Graph renders that as
    HTML, so plain text there would be markup."""
    body = _mapping(draft.get("body"))
    quoted = str(body.get("content") or "")
    if str(body.get("contentType", "")).lower() != "html":
        quoted = text_to_html(quoted)
    if html:
        mine = _signed_html(sanitize_html(content, image_sources(quoted)))
    else:
        signed = _signed_text(content)
        if not signed.strip():
            return None
        mine = text_to_html(signed)
    return {"contentType": "HTML", "content": _into_body(quoted, mine)}


async def _refuse_a_draft(base: str, message: str, what: str) -> dict[str, Any]:
    """The source message's subject; a draft is refused: replying to or
    forwarding one would send what no approval card showed."""
    found = await graph.get(f"{base}/messages/{message}", params={"$select": "isDraft,subject"})
    if found.get("isDraft") is True:
        raise RuntimeError(
            f"Nothing was {what}: this message is a draft, not a mail that was sent or "
            "received. Send a draft with mail_send_draft."
        )
    return found


def _with_added(draft: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """`changes` with its cc/bcc added to those the reply draft already has,
    so a reply-all keeps everyone Graph put on it."""
    merged = dict(changes)
    for prop in ("ccRecipients", "bccRecipients"):
        if prop in merged:
            current = draft.get(prop)
            merged[prop] = [*(current if isinstance(current, list) else []), *merged[prop]]
    return merged


async def _reply_draft(args: dict[str, Any], action: str, what: str) -> tuple[str, str]:
    """A reply draft Graph creates (it holds the quoted original and the
    recipients Graph would use: the sender or a Reply-To, and for reply-all
    everyone on the mail), with the call's cc/bcc added, body and attachments.
    Everyone it then reaches must be exactly `recipients`, the addresses the
    approval card showed. Removed again on any failure here."""
    files = _graph_attachments(args)
    message = _segment(args.get("messageId"), "messageId")
    declared = _declared(args)
    changes = _extras(args)
    base = user_base(args)
    await _refuse_a_draft(base, message, "answered")
    draft = await graph.post(f"{base}/messages/{message}/{action}")
    draft_id = _segment(draft.get("id"), "id of the reply draft")
    try:
        changes = _with_added(draft, changes)
        _check_recipients({**draft, **changes}, declared, what)
        await _finish_reply_draft(base, draft, draft_id, args, changes, files)
    except Exception:
        await _discard(base, draft_id)
        raise
    return base, draft_id


async def _reply(args: dict[str, Any], action: str, what: str) -> Any:
    """Reply and send. Once `/send` was called the draft is the mail, and
    stays, whatever the call answers."""
    base, draft_id = await _reply_draft(args, action, what)
    await graph.post(f"{base}/messages/{draft_id}/send")
    return {"status": "sent"}


async def mail_reply(args: dict[str, Any]) -> Any:
    return await _reply(args, "createReply", "this reply")


async def mail_reply_all(args: dict[str, Any]) -> Any:
    return await _reply(args, "createReplyAll", "this reply-all")


async def mail_create_reply_draft(args: dict[str, Any]) -> Any:
    """A reply inside the thread, kept as a draft: sent later, if at all,
    with mail_send_draft, which binds what it says."""
    reply_all = bool(_bool(args, "replyAll"))
    action = "createReplyAll" if reply_all else "createReply"
    base, draft_id = await _reply_draft(args, action, "this reply draft")
    try:
        found = await graph.get(f"{base}/messages/{draft_id}", params={"$select": "id,webLink"})
    except Exception:
        await _discard(base, draft_id)
        raise
    return {"draftId": draft_id, "webLink": found.get("webLink")}


def _attachment_names(args: dict[str, Any], what: str) -> list[str]:
    names = args.get("attachments")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise RuntimeError(
            f"`attachments` is required: {what} attachments as `name (size bytes)`, "
            "as mail_get shows them for a draft or mail_list_attachments lists them, "
            "or an empty list."
        )
    return sorted(" ".join(n.split()) for n in names)


async def mail_forward(args: dict[str, Any]) -> Any:
    """Forward a sent or received message, bound like mail_send_draft: its
    `subject` and `attachments` must be the original's, so the approval card
    names what goes out. The comment goes into the forward's body, escaped."""
    to = _recipients(args.get("to"), "to")
    if not to:
        raise RuntimeError("`to` needs at least one email address.")
    cc = _recipients(args.get("cc"), "cc")
    if not isinstance(args.get("subject"), str):
        raise RuntimeError(
            "`subject` is required: the subject of the message forwarded, as mail_get shows it."
        )
    names = _attachment_names(args, "the forwarded message's")
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    original = await _refuse_a_draft(base, message, "forwarded")
    attached = await _attachment_entries(base, message)
    differs: list[str] = []
    if _words(str(original.get("subject") or "")) != _words(args["subject"]):
        differs.append(f"subject ({original.get('subject') or 'none'})")
    if attached != names:
        differs.append(f"attachments ({', '.join(attached) or 'none'})")
    if differs:
        raise RuntimeError(
            f"Nothing was forwarded: the message's {', '.join(differs)} is not what this "
            "call shows. Call again with its current values, so the approval shows what "
            "goes out."
        )
    draft = await graph.post(f"{base}/messages/{message}/createForward")
    draft_id = _segment(draft.get("id"), "id of the forward draft")
    try:
        patch: dict[str, Any] = {"toRecipients": to}
        if cc:
            patch["ccRecipients"] = cc
        written = _written_body(draft, str(args.get("comment") or ""), html=False)
        if written is not None:
            patch["body"] = written
        await graph.patch(f"{base}/messages/{draft_id}", patch)
    except Exception:
        await _discard(base, draft_id)
        raise
    await graph.post(f"{base}/messages/{draft_id}/send")
    return {"status": "sent"}


async def mail_create_draft(args: dict[str, Any]) -> Any:
    files = _graph_attachments(args)
    extras = _extras(args)
    base = user_base(args)
    draft: dict[str, Any] = {
        "subject": args["subject"],
        "body": _body(args),
        "toRecipients": _recipients(args.get("to", []), "to"),
        **extras,
    }
    if files:
        draft["attachments"] = files
    return _light_draft(await graph.post(f"{base}/messages", draft))


async def _draft(base: str, draft: str, fields: str) -> dict[str, Any]:
    found = await graph.get(f"{base}/messages/{draft}", params={"$select": fields})
    if found.get("isDraft") is not True:
        raise RuntimeError("This message is not a draft: a sent or received mail stays as it is.")
    return found


async def _original_images(base: str, conversation: object) -> frozenset[str]:
    """The images the quoted original shows: what an HTML draft may keep.

    Graph v1.0 names no "replied-to" message on a draft, so the original is
    the newest sent or received (non-draft) mail of the draft's conversation,
    which is the one Outlook quotes in a reply or forward. Never a draft's own
    body, which the agent wrote; a new draft, alone in its conversation, may
    show none."""
    if not isinstance(conversation, str) or not conversation:
        return frozenset()
    result = await graph.get(
        f"{base}/messages",
        params={
            "$filter": f"{_ANY_TIME} and conversationId eq {_odata(conversation)}",
            "$orderby": "receivedDateTime desc",
            "$select": "id,isDraft,receivedDateTime,body",
            "$top": "10",
        },
    )
    sent = [m for m in result.get("value", []) if isinstance(m, dict) and m.get("isDraft") is False]
    if not sent:
        return frozenset()
    newest = max(sent, key=lambda m: str(m.get("receivedDateTime") or ""))
    return image_sources(str(_mapping(newest.get("body")).get("content") or ""))


async def mail_update_draft(args: dict[str, Any]) -> Any:
    base = user_base(args)
    draft_id = _segment(args.get("draftId"), "draftId")
    html = bool(_bool(args, "html"))
    found = await _draft(base, draft_id, "id,isDraft,conversationId")
    changes: dict[str, Any] = {}
    if "subject" in args:
        changes["subject"] = str(args.get("subject") or "")
    if "body" in args:
        if html:
            shown = await _original_images(base, found.get("conversationId"))
            content = _signed_html(sanitize_html(str(args.get("body") or ""), shown))
            changes["body"] = {"contentType": "HTML", "content": content}
        else:
            changes["body"] = _body(args)
    if "to" in args:
        changes["toRecipients"] = _recipients(args.get("to"), "to")
    for key, prop in (("cc", "ccRecipients"), ("bcc", "bccRecipients")):
        if key in args:
            changes[prop] = _recipients(args.get(key), key)
    changes.update(_extras({"importance": args.get("importance")}))
    if not changes:
        raise RuntimeError("Nothing to change: pass subject, body, to, cc, bcc or importance.")
    return _light_draft(await graph.patch(f"{base}/messages/{draft_id}", changes))


def _words(text: str) -> str:
    return " ".join(text.split())


def _content_text(body: object) -> str:
    """A body's text, whitespace-normalised, without the signature at its end."""
    if isinstance(body, dict):
        content = str(body.get("content") or "")
        is_html = str(body.get("contentType", "")).lower() == "html"
    else:
        content = str(body or "")
        is_html = looks_like_html(content)
    text = _words(html_to_text(content, targets=True) if is_html else content)
    signature = _signature()
    signed = ""
    if signature:
        rendered = (
            html_to_text(signature, targets=True) if looks_like_html(signature) else signature
        )
        signed = _words(rendered)
    if signed and text.casefold().endswith(signed.casefold()):
        text = text[: -len(signed)].rstrip()
    return text


async def mail_send_draft(args: dict[str, Any]) -> Any:
    """Send a draft only as the approval showed it: its recipients, reply-to,
    subject, text (with every link target and image), attachments and
    importance must all be the ones this call names."""
    declared = _declared(args)
    if not isinstance(args.get("subject"), str) or not isinstance(args.get("body"), str):
        raise RuntimeError(
            "`subject` and `body` are required: the draft's current subject and text, "
            "as mail_get shows them."
        )
    names = _attachment_names(args, "the draft's")
    reply_to = _addresses(_recipients(args.get("replyTo"), "replyTo"))
    importance = args.get("importance") or "normal"
    if importance not in _IMPORTANCE:
        raise RuntimeError("`importance` must be low, normal or high.")
    base = user_base(args)
    draft_id = _segment(args.get("draftId"), "draftId")
    found = await _draft(
        base,
        draft_id,
        "id,isDraft,subject,body,importance,replyTo,toRecipients,ccRecipients,bccRecipients",
    )
    _check_recipients(found, declared, "this draft")
    attached = await _attachment_entries(base, draft_id)
    differs: list[str] = []
    if _words(str(found.get("subject") or "")) != _words(args["subject"]):
        differs.append("subject")
    if _content_text(found.get("body")) != _content_text(args["body"]):
        differs.append("text")
    if attached != names:
        differs.append(f"attachments ({', '.join(attached) or 'none'})")
    reply = found.get("replyTo")
    actual_reply_to = _addresses(reply) if isinstance(reply, list) else set()
    if actual_reply_to != reply_to:
        differs.append(f"reply-to ({', '.join(sorted(actual_reply_to)) or 'none'})")
    actual_importance = str(found.get("importance") or "normal")
    if actual_importance.lower() != importance:
        differs.append(f"importance ({actual_importance})")
    if differs:
        raise RuntimeError(
            f"Nothing was sent: the draft's {', '.join(differs)} is not what this call "
            "shows. Read it with mail_get and mail_list_attachments and call again with "
            "its current values, so the approval shows what goes out."
        )
    # The draft could still change between this check and the send. Graph's
    # POST /messages/{id}/send documents no If-Match (an `@odata.etag` or
    # changeKey precondition), so none is sent; the window is this one call.
    await graph.post(f"{base}/messages/{draft_id}/send")
    return {"status": "sent"}


async def mail_flag(args: dict[str, Any]) -> Any:
    status = args.get("status")
    if status not in _FLAG_STATUS:
        raise RuntimeError("`status` must be flagged, complete or notFlagged.")
    flag: dict[str, Any] = {"flagStatus": status}
    if args.get("dueDateTime") not in (None, ""):
        due = _instant(args["dueDateTime"], "dueDateTime")
        # Graph takes a due date only together with a start date.
        start = min(datetime.now(UTC), due)
        flag["startDateTime"] = {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
        flag["dueDateTime"] = {"dateTime": due.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    updated = await graph.patch(f"{base}/messages/{message}", {"flag": flag})
    return {"id": updated.get("id"), "flag": updated.get("flag")}


async def mail_categorize(args: dict[str, Any]) -> Any:
    categories = args.get("categories")
    if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
        raise RuntimeError("`categories` must be a list of category names (empty clears them).")
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    updated = await graph.patch(f"{base}/messages/{message}", {"categories": categories})
    return {"id": updated.get("id"), "categories": updated.get("categories")}


async def mail_list_attachments(args: dict[str, Any]) -> Any:
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    result = await graph.get(
        f"{base}/messages/{message}/attachments",
        params={"$select": "id,name,contentType,size,isInline"},
    )
    return [
        {key: item.get(key) for key in ("id", "name", "contentType", "size", "isInline")}
        for item in result.get("value", [])
    ]


async def mail_get_attachment(args: dict[str, Any]) -> Any:
    """One attachment, as a file: core keeps it as a file of the run."""
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    attachment = _segment(args.get("attachmentId"), "attachmentId")
    found = await graph.get(f"{base}/messages/{message}/attachments/{attachment}")
    if found.get("@odata.type") != "#microsoft.graph.fileAttachment":
        raise RuntimeError(
            "This attachment is not a file (an attached mail, event or link) and cannot be "
            "fetched as one."
        )
    data = base64.b64decode(str(found.get("contentBytes") or ""))
    name = str(found.get("name") or "attachment")
    mime = str(found.get("contentType") or "application/octet-stream")
    return FileContent(
        name=name,
        mime_type=mime,
        data=data,
        details={"id": found.get("id"), "name": name, "contentType": mime, "size": len(data)},
    )


async def mail_move(args: dict[str, Any]) -> Any:
    message = _segment(args.get("messageId"), "messageId")
    destination = _name(args, "destinationFolderId")
    base = user_base(args)
    await _refuse_deleting_folder(base, destination, _NOT_MOVED)
    return await graph.post(
        f"{base}/messages/{message}/move",
        {"destinationId": destination},
    )


async def mail_delete(args: dict[str, Any]) -> Any:
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    await graph.delete(f"{base}/messages/{message}")
    return {"status": "deleted"}


_NOT_LISTED = "No folders were listed"


def _segment_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("`parentFolderId` must be a folder id or a well-known name.")
    return value.strip()


def _folders_path(base: str, parent: object) -> str:
    """The top-level folders, or the child folders of `parent`."""
    if parent in (None, ""):
        return f"{base}/mailFolders"
    return f"{base}/mailFolders/{_segment(parent, 'parentFolderId')}/childFolders"


async def mail_list_folders(args: dict[str, Any]) -> Any:
    """Only the folders a person sees: a `parentFolderId` outside them (the
    mailbox root, Recoverable Items) is refused."""
    base = user_base(args)
    parent = args.get("parentFolderId")
    if parent not in (None, ""):
        await _place_folder(base, _segment_text(parent), _NOT_LISTED, refuse_deleting=False)
    result = await graph.get(
        _folders_path(base, args.get("parentFolderId")),
        params={"$top": "100", "$select": _FOLDER_FIELDS},
    )
    return result.get("value", [])


async def mail_mark_read(args: dict[str, Any]) -> Any:
    base = user_base(args)
    message = _segment(args.get("messageId"), "messageId")
    return await graph.patch(f"{base}/messages/{message}", {"isRead": args.get("isRead", True)})


# --- clean-up: folders, many messages at once, categories, rules -------------

#: Graph's JSON batch takes up to 20 requests, but runs them at once, and
#: Exchange allows only 4 concurrent requests per mailbox: a batch of 20
#: against one mailbox is mostly answered 429. So 4 a batch.
_BATCH_SIZE = 4
#: At most this many messages per bulk call.
_MANY_MAX = 50


def _name(args: dict[str, Any], key: str = "displayName") -> str:
    value = args.get(key)
    name = value.strip() if isinstance(value, str) else ""
    if not name:
        raise RuntimeError(f"`{key}` is required.")
    return name


def _message_ids(args: dict[str, Any]) -> list[str]:
    """1 to 50 message ids, each once, in the order given."""
    value = args.get("messageIds")
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise RuntimeError(f"`messageIds` must be a list of 1 to {_MANY_MAX} message ids.")
    ids = list(dict.fromkeys(value))
    if len(ids) > _MANY_MAX:
        raise RuntimeError(
            f"`messageIds` holds {len(ids)} ids, at most {_MANY_MAX} go in one call: "
            "split them over several calls."
        )
    return ids


def _texts(value: object, label: str, *, empty: bool = False) -> list[str]:
    """A list of non-empty strings, each once (case ignored), in order."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise RuntimeError(f"`{label}` must be a list of names or words.")
    seen: set[str] = set()
    texts: list[str] = []
    for item in value:
        text = item.strip()
        if text.casefold() not in seen:
            seen.add(text.casefold())
            texts.append(text)
    if not texts and not empty:
        raise RuntimeError(f"`{label}` needs at least one entry.")
    return texts


async def _batch(requests: list[dict[str, Any]]) -> list[tuple[int, Any]]:
    """Each `{method, url, body?}` through Graph's `/$batch`, `_BATCH_SIZE`
    a request; the answers `(status, body)` in the order of `requests`.
    Graph answers a batch in any order, so each is matched by its id. A
    batch that fails as a whole answers `(0, None)` for each of its
    requests, and the next batch is still tried: the earlier batches'
    results are never lost to one failure."""
    answers: list[tuple[int, Any]] = []
    for start in range(0, len(requests), _BATCH_SIZE):
        chunk = requests[start : start + _BATCH_SIZE]
        payload: list[dict[str, Any]] = []
        for index, request in enumerate(chunk):
            item: dict[str, Any] = {
                "id": str(index),
                "method": request["method"],
                "url": request["url"],
            }
            if "body" in request:
                item["body"] = request["body"]
                item["headers"] = {"Content-Type": "application/json"}
            payload.append(item)
        try:
            result = await graph.post("/$batch", {"requests": payload})
        except Exception:  # each of this chunk's requests reports it, status 0
            answers.extend((0, None) for _ in chunk)
            continue
        responses = result.get("responses")
        by_id = {
            str(r.get("id")): r
            for r in (responses if isinstance(responses, list) else [])
            if isinstance(r, dict)
        }
        for index in range(len(chunk)):
            answer = by_id.get(str(index))
            if answer is None:
                answers.append((0, None))
                continue
            try:
                status = int(answer.get("status") or 0)
            except (TypeError, ValueError):
                status = 0
            answers.append((status, answer.get("body")))
    return answers


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _failure(message_id: str, status: int, body: object) -> dict[str, Any]:
    """One message the batch could not change, and why."""
    if status in (429, 503, 504):
        reason = f"Microsoft Graph is busy (HTTP {status}): try this one again in a minute."
    elif status == 404:
        reason = "Message not found (HTTP 404): moved or deleted in the meantime?"
    elif status in (401, 403):
        reason = f"Microsoft Graph refused it (HTTP {status}): check the mail permissions."
    elif status == 0:
        reason = (
            "Microsoft Graph gave no answer for this message (busy or unreachable): "
            "try it again in a minute."
        )
    else:
        error = _mapping(_mapping(body).get("error"))
        detail = str(error.get("message") or "")[:200]
        reason = f"Microsoft Graph API error (HTTP {status}): {detail}"
    return {"messageId": message_id, "ok": False, "status": status, "error": reason}


def _message_path(base: str, message_id: str) -> str:
    return f"{base}/messages/{quote(message_id, safe='')}"


#: Folders where mail is as good as deleted: moving mail into one of them,
#: or into a folder inside one, is a deletion and refused like one.
_DELETING_FOLDERS = ("deleteditems", "junkemail")
#: Well-known names outside the folders a person sees: the mailbox's root and
#: Recoverable Items (recoverableitemsroot, ...deletions, ...purges, ...).
#: Refused by name; by id, their walk up never reaches `_TOP_FOLDER`.
_HIDDEN_PREFIXES = ("recoverableitems",)
_ROOT_FOLDER = "root"
#: The top of the folders a person sees. A destination is accepted only once
#: its walk up the tree reaches it; nothing else counts as the top.
_TOP_FOLDER = "msgfolderroot"
#: Every mailbox has these; when one cannot be resolved, nothing moves.
_WELL_KNOWN = (_TOP_FOLDER, *_DELETING_FOLDERS)
#: How many parent folders up a destination is checked.
_FOLDER_DEPTH = 10
_NOT_MOVED = "Nothing was moved"
#: The well-known folder ids of each mailbox (`base`), once all resolved:
#: they never change, so the bridge process asks Graph for them once.
_well_known_ids: dict[str, dict[str, str]] = {}


def _deleting(folder: str, what: str) -> RuntimeError:
    return RuntimeError(
        f"{what}: {folder!r} is Deleted Items or Junk Email (or a folder inside one), "
        "and moving mail there deletes it. These tools never delete mail; a person "
        "does that in Outlook."
    )


def _hidden(folder: str, what: str) -> RuntimeError:
    return RuntimeError(
        f"{what}: {folder!r} is outside the mailbox's visible folders (the mailbox root "
        "or Recoverable Items), where mail is as good as deleted. Choose a folder from "
        "mail_list_folders."
    )


def _unchecked(folder: str, what: str) -> RuntimeError:
    return RuntimeError(
        f"{what}: where {folder!r} sits in the mailbox could not be checked (its parent "
        "folders did not lead to the top of the visible folders), so it might be inside "
        "Deleted Items, Junk Email or Recoverable Items. Choose another folder or try again."
    )


def _hidden_name(folder: str) -> bool:
    name = folder.casefold()
    return name == _ROOT_FOLDER or name.startswith(_HIDDEN_PREFIXES)


async def _well_known_folders(base: str, what: str) -> dict[str, str]:
    """The ids of `_WELL_KNOWN` in this mailbox, cached once all resolved."""
    cached = _well_known_ids.get(base)
    if cached is not None:
        return cached
    answers = await _batch(
        [{"method": "GET", "url": f"{base}/mailFolders/{name}?$select=id"} for name in _WELL_KNOWN]
    )
    resolved: dict[str, str] = {}
    for name, (status, body) in zip(_WELL_KNOWN, answers, strict=True):
        found = _mapping(body).get("id") if _ok(status) else None
        if not isinstance(found, str) or not found:
            raise RuntimeError(
                f"{what}: Microsoft Graph did not name the mailbox's {name} folder "
                f"(HTTP {status}), so where the folder sits could not be checked. Try again."
            )
        resolved[name] = found
    _well_known_ids[base] = resolved
    return resolved


async def _place_folder(base: str, folder: str, what: str, *, refuse_deleting: bool) -> None:
    """Accept `folder` only when its walk up the folder tree reaches the top
    of the visible folders (`msgfolderroot`). Fails closed: a well-known name
    outside them, a lookup that fails, a folder without a parent, a walk that
    passes the mailbox's root or goes deeper than `_FOLDER_DEPTH` is refused.
    With `refuse_deleting`, Deleted Items, Junk Email and anything inside them
    are refused too."""
    if _hidden_name(folder):
        raise _hidden(folder, what)
    if refuse_deleting and folder.casefold() in _DELETING_FOLDERS:
        raise _deleting(folder, what)
    known = await _well_known_folders(base, what)
    top = known[_TOP_FOLDER]
    blocked = {known[name] for name in _DELETING_FOLDERS} if refuse_deleting else set()
    current = folder
    for depth in range(_FOLDER_DEPTH):
        if current in blocked:
            raise _deleting(folder, what)
        if current == top:
            return
        try:
            found = await graph.get(
                f"{base}/mailFolders/{quote(current, safe='')}",
                params={"$select": "id,parentFolderId"},
            )
        except RuntimeError as exc:
            if depth == 0:
                raise  # the folder itself does not exist
            raise _unchecked(folder, what) from exc
        if found.get("id") in blocked:
            raise _deleting(folder, what)
        if found.get("id") == top:
            return
        parent = found.get("parentFolderId")
        if not isinstance(parent, str) or not parent or parent == current:
            raise _unchecked(folder, what)
        current = parent
    raise _unchecked(folder, what)


async def _refuse_deleting_folder(base: str, folder: str, what: str) -> None:
    """Refuse a destination where mail is as good as deleted (Deleted Items,
    Junk Email, Recoverable Items or a folder inside one, by name or by id),
    or one whose place in the visible folders cannot be shown."""
    await _place_folder(base, folder, what, refuse_deleting=True)


def _same_name(item: object, name: str) -> bool:
    """Outlook compares folder, category and rule names case-insensitively."""
    return isinstance(item, dict) and str(item.get("displayName") or "").casefold() == (
        name.casefold()
    )


async def mail_create_folder(args: dict[str, Any]) -> Any:
    """A folder of that name under that parent: the existing one when there
    is one, else a new one."""
    name = _name(args)
    base = user_base(args)
    path = _folders_path(base, args.get("parentFolderId"))
    found = await graph.get(
        path,
        params={"$filter": f"displayName eq {_odata(name)}", "$select": _FOLDER_FIELDS},
    )
    existing = next((f for f in found.get("value", []) if _same_name(f, name)), None)
    folder = existing if existing is not None else await graph.post(path, {"displayName": name})
    return {
        "id": folder.get("id"),
        "displayName": folder.get("displayName"),
        "parentFolderId": folder.get("parentFolderId"),
        "created": existing is None,
    }


async def mail_move_many(args: dict[str, Any]) -> Any:
    """Up to 50 messages into one folder. A moved message gets a new id:
    `newId` is the one to use afterwards."""
    ids = _message_ids(args)
    destination = _name(args, "destinationFolderId")
    base = user_base(args)
    await _refuse_deleting_folder(base, destination, _NOT_MOVED)
    answers = await _batch(
        [
            {
                "method": "POST",
                "url": f"{_message_path(base, mid)}/move",
                "body": {"destinationId": destination},
            }
            for mid in ids
        ]
    )
    results = [
        {"messageId": mid, "ok": True, "newId": _mapping(body).get("id")}
        if _ok(status)
        else _failure(mid, status, body)
        for mid, (status, body) in zip(ids, answers, strict=True)
    ]
    moved = sum(1 for r in results if r["ok"])
    return {"moved": moved, "failed": len(results) - moved, "results": results}


_CATEGORIZE_MODES = ("add", "set")


async def mail_categorize_many(args: dict[str, Any]) -> Any:
    """Categories on up to 50 messages. `add` reads each message's own
    categories first and keeps them; `set` replaces them (an empty list
    clears them). A category set on a message between that read and the
    write is not seen: the window is this one call."""
    mode = args.get("mode")
    if mode not in _CATEGORIZE_MODES:
        raise RuntimeError('`mode` must be "add" (keep existing categories) or "set" (replace).')
    categories = _texts(args.get("categories"), "categories", empty=mode == "set")
    ids = _message_ids(args)
    base = user_base(args)
    results: dict[str, dict[str, Any]] = {}
    wanted: dict[str, list[str]] = {}
    if mode == "set":
        wanted = {mid: categories for mid in ids}
    else:
        reads = await _batch(
            [
                {"method": "GET", "url": f"{_message_path(base, mid)}?$select=id,categories"}
                for mid in ids
            ]
        )
        for mid, (status, body) in zip(ids, reads, strict=True):
            if not _ok(status):
                results[mid] = _failure(mid, status, body)
                continue
            listed = _mapping(body).get("categories")
            current = [
                c for c in (listed if isinstance(listed, list) else []) if isinstance(c, str)
            ]
            have = {c.casefold() for c in current}
            merged = current + [c for c in categories if c.casefold() not in have]
            if merged == current:
                results[mid] = {"messageId": mid, "ok": True, "categories": current}
            else:
                wanted[mid] = merged
    writes = [mid for mid in ids if mid in wanted]
    if writes:
        answers = await _batch(
            [
                {
                    "method": "PATCH",
                    "url": _message_path(base, mid),
                    "body": {"categories": wanted[mid]},
                }
                for mid in writes
            ]
        )
        for mid, (status, body) in zip(writes, answers, strict=True):
            results[mid] = (
                {"messageId": mid, "ok": True, "categories": wanted[mid]}
                if _ok(status)
                else _failure(mid, status, body)
            )
    ordered = [results[mid] for mid in ids]
    updated = sum(1 for r in ordered if r["ok"])
    return {"updated": updated, "failed": len(ordered) - updated, "results": ordered}


#: Graph's category colours are presets 0 to 24, in this order.
_COLOR_NAMES = (
    "red", "orange", "brown", "yellow", "green", "teal", "olive", "blue", "purple",
    "cranberry", "steel", "darkSteel", "gray", "darkGray", "black", "darkRed",
    "darkOrange", "darkBrown", "darkYellow", "darkGreen", "darkTeal", "darkOlive",
    "darkBlue", "darkPurple", "darkCranberry",
)  # fmt: skip
_COLORS: dict[str, str] = {
    **{name.casefold(): f"preset{i}" for i, name in enumerate(_COLOR_NAMES)},
    **{f"preset{i}": f"preset{i}" for i in range(len(_COLOR_NAMES))},
    "none": "none",
}


def _color(value: object) -> str | None:
    if value in (None, ""):
        return None
    key = value.replace(" ", "").replace("_", "").casefold() if isinstance(value, str) else ""
    if key not in _COLORS:
        raise RuntimeError(
            "`color` must be preset0 to preset24, none, or one of "
            + ", ".join(_COLOR_NAMES)
            + " (in this order: red is preset0, darkCranberry preset24)."
        )
    return _COLORS[key]


def _categories_path(base: str) -> str:
    return f"{base}/outlook/masterCategories"


def _light_category(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in ("id", "displayName", "color")}


async def mail_list_categories(args: dict[str, Any]) -> Any:
    base = user_base(args)
    result = await graph.get(_categories_path(base))
    return [_light_category(c) for c in result.get("value", []) if isinstance(c, dict)]


async def mail_create_category(args: dict[str, Any]) -> Any:
    """A category of the mailbox's list: the existing one of that name when
    there is one (never changed), else a new one."""
    name = _name(args)
    color = _color(args.get("color"))
    base = user_base(args)
    listed = await graph.get(_categories_path(base))
    existing = next((c for c in listed.get("value", []) if _same_name(c, name)), None)
    if existing is not None:
        return {**_light_category(existing), "created": False}
    body: dict[str, Any] = {"displayName": name}
    if color:
        body["color"] = color
    created = await graph.post(_categories_path(base), body)
    return {**_light_category(created), "created": True}


#: What a rule may test, and what it may do: nothing that sends mail out of
#: the mailbox or deletes it.
_TEXT_CONDITIONS = ("senderContains", "subjectContains", "bodyContains", "headerContains")
_FLAG_CONDITIONS = ("sentToMe", "hasAttachments")
_CONDITIONS = (*_TEXT_CONDITIONS, "fromAddresses", *_FLAG_CONDITIONS)
_ACTIONS = (
    "moveToFolder", "assignCategories", "markAsRead", "markImportance", "stopProcessingRules",
)  # fmt: skip
_REFUSED_ACTIONS = {
    "forwardTo": "forward mail",
    "forwardAsAttachmentTo": "forward mail",
    "redirectTo": "redirect mail",
    "delete": "delete mail",
    "permanentDelete": "delete mail",
}


def _rule_conditions(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError('`conditions` must be an object, e.g. {"senderContains": ["news@"]}.')
    conditions: dict[str, Any] = {}
    for key, item in value.items():
        label = f"conditions.{key}"
        if key in _TEXT_CONDITIONS:
            conditions[key] = _texts(item, label)
        elif key == "fromAddresses":
            if not isinstance(item, list) or not item:
                raise RuntimeError(f"`{label}` must be a list of email addresses.")
            conditions[key] = _recipients(item, label)
        elif key in _FLAG_CONDITIONS:
            conditions[key] = _bool(value, key)
        else:
            raise RuntimeError(
                f"`{label}` is not allowed: a rule here may test only {', '.join(_CONDITIONS)}."
            )
    conditions = {k: v for k, v in conditions.items() if v is not None}
    if not any(v is not False for v in conditions.values()):
        raise RuntimeError(
            "A rule needs at least one condition that narrows it down; without one it "
            "acts on every mail that arrives."
        )
    return conditions


def _rule_actions(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError('`actions` must be an object, e.g. {"moveToFolder": "<folder id>"}.')
    for key in value:
        if key in _REFUSED_ACTIONS:
            raise RuntimeError(
                f"A rule may not {_REFUSED_ACTIONS[key]} (`actions.{key}`). A rule that "
                "forwards or redirects sends every matching mail out of the mailbox, one "
                "that deletes destroys it: a person sets such a rule up in Outlook itself."
            )
    actions: dict[str, Any] = {}
    for key, item in value.items():
        label = f"actions.{key}"
        if key == "moveToFolder":
            if not isinstance(item, str) or not item.strip():
                raise RuntimeError(f"`{label}` must be a folder id (mail_list_folders).")
            actions[key] = item.strip()
        elif key == "assignCategories":
            actions[key] = _texts(item, label)
        elif key in ("markAsRead", "stopProcessingRules"):
            actions[key] = _bool(value, key)
        elif key == "markImportance":
            if item not in _IMPORTANCE:
                raise RuntimeError(f"`{label}` must be low, normal or high.")
            actions[key] = item
        else:
            raise RuntimeError(
                f"`{label}` is not allowed: a rule here may only {', '.join(_ACTIONS)}."
            )
    actions = {k: v for k, v in actions.items() if v is not None}
    if not any(v is not False for v in actions.values()):
        raise RuntimeError("A rule needs at least one action, e.g. moveToFolder.")
    return actions


def _sequence(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = int(str(value))
    except ValueError:
        number = 0
    if isinstance(value, bool) or number < 1:
        raise RuntimeError("`sequence` must be a whole number, 1 or more.")
    return number


def _rules_path(base: str) -> str:
    return f"{base}/mailFolders/inbox/messageRules"


_RULE_FIELDS = (
    "id", "displayName", "sequence", "isEnabled", "hasError", "isReadOnly", "conditions",
    "actions", "exceptions",
)  # fmt: skip


async def mail_list_rules(args: dict[str, Any]) -> Any:
    base = user_base(args)
    result = await graph.get(_rules_path(base))
    return [
        {key: item[key] for key in _RULE_FIELDS if key in item}
        for item in result.get("value", [])
        if isinstance(item, dict)
    ]


async def mail_create_rule(args: dict[str, Any]) -> Any:
    """An inbox rule from the safe subset; it acts on all mail still to
    come. An existing rule of that name is never overwritten."""
    name = _name(args)
    conditions = _rule_conditions(args.get("conditions"))
    actions = _rule_actions(args.get("actions"))
    sequence = _sequence(args.get("sequence"))
    base = user_base(args)
    if "moveToFolder" in actions:
        await _refuse_deleting_folder(base, actions["moveToFolder"], "No rule was created")
    path = _rules_path(base)
    existing = [r for r in (await graph.get(path)).get("value", []) if isinstance(r, dict)]
    same = next((r for r in existing if _same_name(r, name)), None)
    if same is not None:
        raise RuntimeError(
            f"A rule named {same.get('displayName')!r} exists already (id {same.get('id')}). "
            "Rules are never overwritten: keep it, or choose another name."
        )
    if sequence is None:
        numbers = [r.get("sequence") for r in existing]
        sequence = max((n for n in numbers if isinstance(n, int)), default=0) + 1
    created = await graph.post(
        path,
        {
            "displayName": name,
            "sequence": sequence,
            "isEnabled": True,
            "conditions": conditions,
            "actions": actions,
        },
    )
    return {key: created.get(key) for key in ("id", "displayName", "sequence", "isEnabled")}


async def mail_delete_rule(args: dict[str, Any]) -> Any:
    rule = args.get("ruleId")
    segment = _segment(rule, "ruleId")
    base = user_base(args)
    await graph.delete(f"{_rules_path(base)}/{segment}")
    return {"status": "deleted", "ruleId": rule}


#: Appended to every description below, so the addressing rule is stated on the
#: surface the model actually reads rather than only in this file's docstring.
_MAILBOX = (
    " Acts on the mailbox named by `userId`, or the connection's configured "
    "default mailbox when `userId` is omitted."
)

_ADDRESSES: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Email addresses, e.g. a@example.com or Ann Doe <a@example.com>.",
}
_IMPORTANCE_PROPERTY: dict[str, Any] = {"type": "string", "enum": list(_IMPORTANCE)}
_HTML_PROPERTY: dict[str, Any] = {
    "type": "boolean",
    "description": (
        "Write `body` as HTML (default: plain text). Only simple formatting is kept: "
        "no scripts, styles or remote images."
    ),
}
_RECIPIENTS_PROPERTY: dict[str, Any] = {
    **_ADDRESSES,
    "description": (
        "Every address the mail goes to (to, cc and bcc), exactly. Refused, and nothing "
        "sent, when it differs from whom the mail would reach."
    ),
}
_COMPOSE: dict[str, Any] = {
    "cc": _ADDRESSES,
    "bcc": _ADDRESSES,
    "importance": _IMPORTANCE_PROPERTY,
    "html": _HTML_PROPERTY,
}
_SIGNED = " The mailbox signature is added when one is configured."


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> Tool:
    return Tool(
        name=name,
        description=description + _MAILBOX,
        inputSchema={
            "type": "object",
            "properties": {**properties, **USER_ID_PROPERTY},
            "required": required,
        },
    )


_MESSAGE_ID = {"messageId": {"type": "string"}}
_MESSAGE_IDS: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "minItems": 1,
    "maxItems": _MANY_MAX,
}
_WORDS: dict[str, Any] = {"type": "array", "items": {"type": "string"}}

TOOLS: list[Tool] = [
    _tool(
        "mail_search",
        "Search a mailbox for messages matching a query. Returns light fields; open one "
        "with mail_get.",
        {"query": {"type": "string"}},
        ["query"],
    ),
    _tool(
        "mail_list_messages",
        "List the newest messages of one folder, lightly (no bodies), optionally "
        "filtered. `folder` is a well-known name (inbox, sentitems, drafts, archive) or "
        "a folder id from mail_list_folders. At most 200 per call; a full page means "
        "there may be more: call again with `skip` raised by `top`. `compact` leaves out "
        "the preview, for surveying many messages.",
        {
            "folder": {"type": "string", "default": "inbox"},
            "top": {"type": "integer", "minimum": 1, "maximum": _LIST_MAX, "default": 25},
            "skip": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "How many messages to leave out first, for the next page.",
            },
            "compact": {
                "type": "boolean",
                "default": False,
                "description": "Only id, subject, from, date, read, attachments, categories.",
            },
            "filter": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "description": "Sender address."},
                    "unread": {"type": "boolean"},
                    "since": {"type": "string", "description": "ISO 8601 date or time."},
                    "hasAttachments": {"type": "boolean"},
                    "flagged": {"type": "boolean"},
                },
            },
            "orderby": {"type": "string", "enum": list(_ORDER)},
        },
        [],
    ),
    _tool(
        "mail_get_thread",
        "All messages of one conversation, oldest first, each with only its own new "
        "text (`uniqueBody`), `isDraft`, `sentDateTime`, its follow-up `flag` and "
        "`webLink`. Give "
        "`conversationId`, or a `messageId` of the thread. A draft (`isDraft: true`) "
        "was never sent.",
        {
            "conversationId": {"type": "string"},
            "messageId": {"type": "string"},
            "top": {"type": "integer", "minimum": 1, "maximum": 25, "default": 25},
        },
        [],
    ),
    _tool(
        "mail_get",
        'Get one message by id, with its body as plain text. Ask `format: "html"` '
        "only when the formatting itself matters.",
        {**_MESSAGE_ID, "format": {"type": "string", "enum": ["text", "html"]}},
        ["messageId"],
    ),
    _tool(
        "mail_list_attachments",
        "List a message's attachments: id, name, type and size.",
        _MESSAGE_ID,
        ["messageId"],
    ),
    _tool(
        "mail_get_attachment",
        "Fetch one attachment of a message, with an id from mail_list_attachments. It is "
        "kept as a file of this run, whose id the result names: pass that id to attach "
        "it elsewhere.",
        {**_MESSAGE_ID, "attachmentId": {"type": "string"}},
        ["messageId", "attachmentId"],
    ),
    _tool(
        "mail_send",
        "Send a new email." + _SIGNED,
        {
            "to": _ADDRESSES,
            "subject": {"type": "string"},
            "body": {"type": "string"},
            **_COMPOSE,
            "attachments": ATTACHMENTS_SCHEMA,
        },
        ["to", "subject", "body"],
    ),
    _tool(
        "mail_reply",
        "Reply to the sender of a message, quoting it; `cc`/`bcc` add people. Read the "
        "message with mail_get first: the reply goes to its replyTo when it has one, "
        "else to its from; `recipients` lists exactly that plus any `cc`/`bcc` you "
        "add." + _SIGNED,
        {
            **_MESSAGE_ID,
            "body": {"type": "string"},
            "recipients": _RECIPIENTS_PROPERTY,
            **_COMPOSE,
            "attachments": ATTACHMENTS_SCHEMA,
        },
        ["messageId", "body", "recipients"],
    ),
    _tool(
        "mail_reply_all",
        "Reply to the sender and everyone else on a message, quoting it. `recipients` "
        "lists every address it reaches: the message's replyTo (or from), toRecipients "
        "and ccRecipients (see mail_get), without this mailbox's own address, plus any "
        "`cc`/`bcc` you add." + _SIGNED,
        {
            **_MESSAGE_ID,
            "body": {"type": "string"},
            "recipients": _RECIPIENTS_PROPERTY,
            **_COMPOSE,
            "attachments": ATTACHMENTS_SCHEMA,
        },
        ["messageId", "body", "recipients"],
    ),
    _tool(
        "mail_forward",
        "Forward a sent or received message (never a draft), with its attachments, to "
        "new recipients, with an optional plain-text comment above it. Read it with "
        "mail_get and mail_list_attachments first and copy its `subject` and "
        "`attachments`: refused, and nothing sent, when they differ." + _SIGNED,
        {
            **_MESSAGE_ID,
            "to": _ADDRESSES,
            "cc": _ADDRESSES,
            "comment": {"type": "string"},
            "subject": {
                "type": "string",
                "description": "The forwarded message's subject, as mail_get shows it.",
            },
            "attachments": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "The forwarded message's attachments as `name (size bytes)`, e.g. "
                    "`offer.pdf (48213 bytes)`, from mail_list_attachments; [] when none."
                ),
            },
        },
        ["messageId", "to", "subject", "attachments"],
    ),
    _tool(
        "mail_create_draft",
        "Create a draft email without sending it." + _SIGNED,
        {
            "to": _ADDRESSES,
            "subject": {"type": "string"},
            "body": {"type": "string"},
            **_COMPOSE,
            "attachments": ATTACHMENTS_SCHEMA,
        },
        ["subject", "body"],
    ),
    _tool(
        "mail_create_reply_draft",
        "Draft a reply inside a message's thread without sending it, quoting the "
        "original; `replyAll` answers everyone on it. Read the message with mail_get "
        "first: `recipients` lists exactly whom it reaches (replyTo, or from; for "
        "replyAll also toRecipients and ccRecipients, without this mailbox's own "
        "address; plus any `cc`/`bcc` you add). Send it later with mail_send_draft." + _SIGNED,
        {
            **_MESSAGE_ID,
            "replyAll": {"type": "boolean", "default": False},
            "recipients": _RECIPIENTS_PROPERTY,
            "body": {"type": "string"},
            **_COMPOSE,
            "attachments": ATTACHMENTS_SCHEMA,
        },
        ["messageId", "recipients", "body"],
    ),
    _tool(
        "mail_update_draft",
        "Change a draft: only the fields given change; `body` replaces the whole body, "
        "and `to`/`cc`/`bcc` replace that list.",
        {
            "draftId": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "to": _ADDRESSES,
            **_COMPOSE,
        },
        ["draftId"],
    ),
    _tool(
        "mail_send_draft",
        "Send a draft as it is. Read it with mail_get first and copy what it shows: "
        "`recipients` (its to, cc and bcc), `subject`, `body`, `attachments`, and "
        "`replyTo` and `importance` when set. Refused, and nothing sent, when the draft "
        "differs in any of them.",
        {
            "draftId": {"type": "string"},
            "recipients": _RECIPIENTS_PROPERTY,
            "subject": {"type": "string"},
            "body": {
                "type": "string",
                "description": (
                    "The draft's text exactly as mail_get shows it, with every address "
                    "it links to as `[link: url]` and every one it loads as "
                    "`[resource: url]`."
                ),
            },
            "attachments": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "The draft's attachments as `name (size bytes)`, e.g. "
                    "`offer.pdf (48213 bytes)`, as mail_get lists them; [] when none."
                ),
            },
            "replyTo": {**_ADDRESSES, "description": "The draft's replyTo addresses, if any."},
            "importance": _IMPORTANCE_PROPERTY,
        },
        ["draftId", "recipients", "subject", "body", "attachments"],
    ),
    _tool(
        "mail_move",
        "Move a message to a different folder.",
        {**_MESSAGE_ID, "destinationFolderId": {"type": "string"}},
        ["messageId", "destinationFolderId"],
    ),
    _tool("mail_delete", "Delete a message.", _MESSAGE_ID, ["messageId"]),
    _tool(
        "mail_list_folders",
        "List a mailbox's top-level folders (up to 100), or the child folders of "
        "`parentFolderId`: id, name, parent and item counts.",
        {"parentFolderId": {"type": "string"}},
        [],
    ),
    _tool(
        "mail_mark_read",
        "Mark a message read or unread.",
        {**_MESSAGE_ID, "isRead": {"type": "boolean"}},
        ["messageId"],
    ),
    _tool(
        "mail_flag",
        "Flag a message for follow-up, mark the flag complete, or clear it.",
        {
            **_MESSAGE_ID,
            "status": {"type": "string", "enum": list(_FLAG_STATUS)},
            "dueDateTime": {"type": "string", "description": "ISO 8601, UTC when no zone."},
        },
        ["messageId", "status"],
    ),
    _tool(
        "mail_categorize",
        "Set a message's categories (Outlook colour categories, by name); an empty list "
        "clears them.",
        {**_MESSAGE_ID, "categories": {"type": "array", "items": {"type": "string"}}},
        ["messageId", "categories"],
    ),
    _tool(
        "mail_create_folder",
        "Create a mail folder, at the top level or under `parentFolderId` (an id or a "
        "well-known name such as inbox). When one of that name is there already it is "
        "returned instead (`created: false`), never a second one.",
        {"displayName": {"type": "string"}, "parentFolderId": {"type": "string"}},
        ["displayName"],
    ),
    _tool(
        "mail_move_many",
        "Move up to 50 messages into one folder at once. Returns a result per message; "
        "a moved message has a new id (`newId`).",
        {"messageIds": _MESSAGE_IDS, "destinationFolderId": {"type": "string"}},
        ["messageIds", "destinationFolderId"],
    ),
    _tool(
        "mail_categorize_many",
        'Categorize up to 50 messages at once. `mode` "add" keeps each message\'s '
        'existing categories; "set" replaces them (an empty list clears them). Returns '
        "a result per message.",
        {
            "messageIds": _MESSAGE_IDS,
            "categories": {"type": "array", "items": {"type": "string"}},
            "mode": {"type": "string", "enum": list(_CATEGORIZE_MODES)},
        },
        ["messageIds", "categories", "mode"],
    ),
    _tool(
        "mail_list_categories",
        "List the mailbox's Outlook categories: name and colour preset.",
        {},
        [],
    ),
    _tool(
        "mail_create_category",
        "Add a category to the mailbox's list. When one of that name exists it is "
        "returned unchanged (`created: false`).",
        {
            "displayName": {"type": "string"},
            "color": {
                "type": "string",
                "description": (
                    "preset0 to preset24, or a name: red, orange, brown, yellow, green, "
                    "teal, olive, blue, purple, cranberry, steel, darkSteel, gray, "
                    "darkGray, black, darkRed, darkOrange, darkBrown, darkYellow, "
                    "darkGreen, darkTeal, darkOlive, darkBlue, darkPurple, darkCranberry "
                    "(preset0 to preset24 in this order)."
                ),
            },
        },
        ["displayName"],
    ),
    _tool(
        "mail_list_rules",
        "List the inbox rules: name, order (`sequence`), whether enabled, conditions and actions.",
        {},
        [],
    ),
    _tool(
        "mail_create_rule",
        "Create an inbox rule; it acts on all mail still to come. Conditions: "
        "senderContains, fromAddresses, subjectContains, bodyContains, headerContains "
        "(lists), sentToMe, hasAttachments (true/false). Actions: moveToFolder (a folder "
        "id), assignCategories (names), markAsRead, markImportance (low, normal, high), "
        "stopProcessingRules. Forwarding, redirecting and deleting are refused: a person "
        "sets those up in Outlook. A rule of the same name is never overwritten. "
        "`sequence` defaults to after the existing rules.",
        {
            "displayName": {"type": "string"},
            "conditions": {
                "type": "object",
                "properties": {
                    "senderContains": _WORDS,
                    "fromAddresses": _ADDRESSES,
                    "subjectContains": _WORDS,
                    "bodyContains": _WORDS,
                    "headerContains": _WORDS,
                    "sentToMe": {"type": "boolean"},
                    "hasAttachments": {"type": "boolean"},
                },
            },
            "actions": {
                "type": "object",
                "properties": {
                    "moveToFolder": {"type": "string"},
                    "assignCategories": _WORDS,
                    "markAsRead": {"type": "boolean"},
                    "markImportance": _IMPORTANCE_PROPERTY,
                    "stopProcessingRules": {"type": "boolean"},
                },
            },
            "sequence": {"type": "integer", "minimum": 1},
        },
        ["displayName", "conditions", "actions"],
    ),
    _tool(
        "mail_delete_rule",
        "Delete an inbox rule by its id from mail_list_rules.",
        {"ruleId": {"type": "string"}},
        ["ruleId"],
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "mail_search": mail_search,
    "mail_list_messages": mail_list_messages,
    "mail_get_thread": mail_get_thread,
    "mail_get": mail_get,
    "mail_send": mail_send,
    "mail_reply": mail_reply,
    "mail_reply_all": mail_reply_all,
    "mail_forward": mail_forward,
    "mail_create_draft": mail_create_draft,
    "mail_create_reply_draft": mail_create_reply_draft,
    "mail_update_draft": mail_update_draft,
    "mail_send_draft": mail_send_draft,
    "mail_move": mail_move,
    "mail_delete": mail_delete,
    "mail_list_folders": mail_list_folders,
    "mail_mark_read": mail_mark_read,
    "mail_flag": mail_flag,
    "mail_categorize": mail_categorize,
    "mail_list_attachments": mail_list_attachments,
    "mail_get_attachment": mail_get_attachment,
    "mail_create_folder": mail_create_folder,
    "mail_move_many": mail_move_many,
    "mail_categorize_many": mail_categorize_many,
    "mail_list_categories": mail_list_categories,
    "mail_create_category": mail_create_category,
    "mail_list_rules": mail_list_rules,
    "mail_create_rule": mail_create_rule,
    "mail_delete_rule": mail_delete_rule,
}
