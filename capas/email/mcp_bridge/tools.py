"""The mail tools. Each handler reads the login from the bridge's environment
(core sets it from the agent's mailbox login when it launches the bridge,
through `credential_env_fields`), runs the blocking protocol work in a thread
and returns plain JSON-serialisable data; `__main__.py` wraps it for MCP.

A failure is raised as a `MailError`, whose message is safe to show: our own
wording, with the passwords removed from anything a server said.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from mcp.types import Tool

from . import calendar, contacts, jmap_mail, mailbox
from .mailbox import Account, MailError


@dataclass(frozen=True)
class FileContent:
    """A tool result that is a file. `__main__.py` sends it as MCP binary
    content, which core keeps as a file of the run; the model reads
    `details` and core's reference to the file, never the bytes."""

    name: str
    mime_type: str
    data: bytes
    details: dict[str, Any]


def _account() -> Account:
    return Account.from_env(os.environ)


def _mail(account: Account) -> ModuleType:
    """The module that works this login's mail: `jmap_mail` for JMAP,
    `mailbox` for IMAP, POP3 and SMTP. Both have the same functions,
    arguments and answers."""
    return jmap_mail if account.incoming_protocol == "jmap" else mailbox


async def _run(fn: str, *args: Any, module: ModuleType | None = None, **kwargs: Any) -> Any:
    """Run the function `fn` of `module` (else the login's mail module,
    `_mail`) with the login, in a thread."""
    account = _account()
    work = getattr(module or _mail(account), fn)
    try:
        return await asyncio.to_thread(work, account, *args, **kwargs)
    except MailError:
        raise
    except Exception as exc:
        text = mailbox.scrub(f"{type(exc).__name__}: {exc}", account)[:300]
        raise MailError(f"The mail tool failed: {text}") from None


def _text(args: dict[str, Any], key: str, *, required: bool = False) -> str:
    value = args.get(key)
    if value is None or value == "":
        if required:
            raise MailError(f"`{key}` is required.")
        return ""
    if not isinstance(value, str | int):
        raise MailError(f"`{key}` must be text.")
    return str(value)


def _list(
    args: dict[str, Any], key: str, *, required: bool = False, what: str = "addresses"
) -> list[str]:
    value = args.get(key)
    if value is None or value == [] or value == "":
        if required:
            raise MailError(f"`{key}` is required.")
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise MailError(f"`{key}` must be a list of {what}.")
    return list(value)


def _bool(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _attachments(args: dict[str, Any]) -> list[dict[str, Any]]:
    value = args.get("attachments") or []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise MailError("`attachments` must be a list of {file} or {name, text | content_base64}.")
    return value


async def mail_list_folders(args: dict[str, Any]) -> Any:
    return await _run("list_folders")


async def mail_search(args: dict[str, Any]) -> Any:
    limit = args.get("limit") or mailbox.DEFAULT_SEARCH_LIMIT
    if not isinstance(limit, int):
        raise MailError("`limit` must be a number.")
    return await _run(
        "search",
        folder=_text(args, "folder") or "INBOX",
        sender=_text(args, "from"),
        to=_text(args, "to"),
        subject=_text(args, "subject"),
        text=_text(args, "text"),
        since=_text(args, "since"),
        before=_text(args, "before"),
        unread_only=_bool(args, "unread_only", False),
        limit=limit,
    )


async def mail_get(args: dict[str, Any]) -> Any:
    return await _run("get", _text(args, "id", required=True))


async def mail_get_attachment(args: dict[str, Any]) -> Any:
    found = await _run(
        "get_attachment",
        _text(args, "id", required=True),
        _text(args, "attachment_id", required=True),
    )
    data = found.pop("data")
    text = found.pop("text", None)
    truncated = found.pop("text_truncated", False)
    details = dict(found)
    if text is not None:
        details["content"] = text
        details["content_truncated"] = truncated
    return FileContent(name=found["name"], mime_type=found["type"], data=data, details=details)


async def mail_send(args: dict[str, Any]) -> Any:
    return await _run(
        "send",
        to=_list(args, "to", required=True),
        cc=_list(args, "cc"),
        bcc=_list(args, "bcc"),
        subject=_text(args, "subject"),
        body=_text(args, "body"),
        attachments=_attachments(args),
    )


async def mail_reply(args: dict[str, Any]) -> Any:
    return await _run(
        "reply",
        _text(args, "id", required=True),
        body=_text(args, "body", required=True),
        reply_all=_bool(args, "reply_all", False),
        attachments=_attachments(args),
    )


async def mail_draft(args: dict[str, Any]) -> Any:
    reply_to = _text(args, "reply_to")
    return await _run(
        "draft",
        body=_text(args, "body", required=True),
        reply_to=reply_to,
        reply_all=_bool(args, "reply_all", False),
        to=_list(args, "to", required=not reply_to),
        subject=_text(args, "subject"),
        cc=_list(args, "cc"),
        bcc=_list(args, "bcc"),
        attachments=_attachments(args),
    )


async def mail_forward(args: dict[str, Any]) -> Any:
    return await _run(
        "forward",
        _text(args, "id", required=True),
        to=_list(args, "to", required=True),
        cc=_list(args, "cc"),
        body=_text(args, "body"),
        attachments=_attachments(args),
    )


async def mail_move(args: dict[str, Any]) -> Any:
    return await _run(
        "move", _text(args, "id", required=True), _text(args, "folder", required=True)
    )


async def mail_mark_read(args: dict[str, Any]) -> Any:
    return await _run("mark_read", _text(args, "id", required=True), _bool(args, "read", True))


async def mail_delete(args: dict[str, Any]) -> Any:
    return await _run("delete", _text(args, "id", required=True))


# --- calendar ---------------------------------------------------------------------


def _int(args: dict[str, Any], key: str) -> Any:
    value = args.get(key)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return value


async def calendar_list_calendars(args: dict[str, Any]) -> Any:
    return await _run("list_calendars", module=calendar)


async def calendar_list_events(args: dict[str, Any]) -> Any:
    return await _run(
        "list_events",
        module=calendar,
        start=_text(args, "start"),
        end=_text(args, "end"),
        calendar_id=_text(args, "calendarId"),
        text=_text(args, "text"),
        limit=_int(args, "limit"),
    )


async def calendar_get_event(args: dict[str, Any]) -> Any:
    return await _run("get_event", _text(args, "eventId", required=True), module=calendar)


async def calendar_check_free_busy(args: dict[str, Any]) -> Any:
    return await _run(
        "check_free_busy",
        module=calendar,
        start=_text(args, "start", required=True),
        end=_text(args, "end", required=True),
        attendees=_list(args, "attendees"),
        duration_minutes=_int(args, "duration_minutes"),
    )


def _optional(args: dict[str, Any], key: str) -> str | None:
    """`args[key]` as text, or None when the call leaves it out."""
    return None if args.get(key) is None else _text(args, key)


async def calendar_create_event(args: dict[str, Any]) -> Any:
    return await _run(
        "create_event",
        module=calendar,
        subject=_text(args, "subject", required=True),
        start=_text(args, "start", required=True),
        end=_text(args, "end", required=True),
        attendees=_list(args, "attendees"),
        location=_text(args, "location"),
        body=_text(args, "body"),
        calendar_id=_text(args, "calendarId"),
        time_zone=_text(args, "timeZone"),
    )


def _attendees(args: dict[str, Any]) -> list[str]:
    """`attendees` as given; required, but may be an empty list."""
    if "attendees" not in args or args["attendees"] is None:
        raise MailError("`attendees` is required (an empty list when there are none).")
    return _list(args, "attendees")


def _resources(args: dict[str, Any]) -> list[str]:
    """`resources` (the event's rooms) as given; required, so the approval
    always shows them, but may be an empty list."""
    if "resources" not in args or args["resources"] is None:
        raise MailError("`resources` is required (an empty list when there are none).")
    return _list(args, "resources", what="rooms")


async def calendar_update_event(args: dict[str, Any]) -> Any:
    return await _run(
        "update_event",
        module=calendar,
        event_id=_text(args, "eventId", required=True),
        subject=_text(args, "subject", required=True),
        start=_text(args, "start", required=True),
        end=_text(args, "end", required=True),
        attendees=_attendees(args),
        current_subject=_text(args, "current_subject", required=True),
        current_start=_text(args, "current_start", required=True),
        remove_attendees=_list(args, "remove_attendees"),
        resources=_resources(args),
        location=_optional(args, "location"),
        body=_optional(args, "body"),
        comment=_text(args, "comment"),
    )


async def calendar_cancel_event(args: dict[str, Any]) -> Any:
    return await _run(
        "cancel_event",
        module=calendar,
        event_id=_text(args, "eventId", required=True),
        subject=_text(args, "subject", required=True),
        start=_text(args, "start", required=True),
        attendees=_attendees(args),
        resources=_resources(args),
        comment=_text(args, "comment"),
    )


async def calendar_respond_to_invite(args: dict[str, Any]) -> Any:
    return await _run(
        "respond_to_invite",
        module=calendar,
        event_id=_text(args, "eventId", required=True),
        response=_text(args, "response", required=True),
        subject=_text(args, "subject", required=True),
        start=_text(args, "start", required=True),
        organizer=_text(args, "organizer", required=True),
        comment=_text(args, "comment"),
    )


# --- contacts ---------------------------------------------------------------------


async def contacts_search(args: dict[str, Any]) -> Any:
    return await _run(
        "search_contacts",
        _text(args, "query", required=True),
        module=contacts,
        limit=_int(args, "limit"),
    )


async def contacts_get(args: dict[str, Any]) -> Any:
    return await _run("get_contact", _text(args, "contactId", required=True), module=contacts)


_ID = {
    "type": "string",
    "description": "The mail id from mail_search, mail_get or the new-mail event.",
}
_ADDRESSES = {"type": "array", "items": {"type": "string"}}
_ATTACHMENTS = {
    "type": "array",
    "description": (
        "Files to attach, at most 25 MB together. Each is {file} with the id of a "
        "file of this run (from mail_get_attachment or write_output_file), or "
        "{name, text} for a short text; `name` and `type` (a MIME type) override the file's."
    ),
    "items": {
        "type": "object",
        "properties": {
            # oc8 swaps the id for the file itself (oc8.agent.run_files).
            "file": {"type": "string", "description": "A run file's id.", "x-oc8-file": True},
            "name": {"type": "string"},
            "text": {"type": "string"},
            "content_base64": {
                "type": "string",
                "description": "Only where there is no file to name; prefer `file`.",
            },
            "type": {"type": "string"},
        },
    },
}
_POP3 = " On a POP3 mailbox this tool is not available."
_LIMITS = (
    " At most 50 recipients. The mail is marked Auto-Submitted (auto-replied for a "
    "reply, auto-generated otherwise). On IMAP and JMAP a copy is kept in the Sent folder, "
    "unless the login turns that off or the provider keeps its own; a note says when none "
    "was kept."
)

_EVENT_ID = {
    "type": "string",
    "description": "The event id from calendar_list_events or calendar_get_event.",
}
_TIME = (
    "ISO 8601. With an offset (2026-12-10T14:00+01:00) it is that instant; without "
    "one (2026-12-10T14:00) it is read in the mailbox's time zone; a date alone "
    "(2026-12-10) is a whole day."
)
_SHOWN = " Times are shown in the mailbox's time zone (ISO 8601 with offset, and `time_zone`)."
_RESOURCES = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "The event's present rooms and resources, exactly as calendar_get_event "
        "shows them in `resources`; [] for none."
    ),
}

TOOLS: list[Tool] = [
    Tool(
        name="mail_list_folders",
        description="List the mailbox's folders." + _POP3,
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="mail_search",
        description=(
            "Search the mailbox, newest first. Every filter is optional; text filters "
            "match when the field contains the value. Returns each mail's id, sender, "
            "recipients, subject, date, whether it is unread and whether it was answered "
            "(a reply was sent). On POP3 only the inbox exists, there are no unread or "
            "answered flags, and the newest 200 mails are searched."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "Default INBOX."},
                "from": {"type": "string"},
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "text": {"type": "string", "description": "Anywhere in the mail."},
                "since": {"type": "string", "description": "YYYY-MM-DD, inclusive."},
                "before": {"type": "string", "description": "YYYY-MM-DD, exclusive."},
                "unread_only": {"type": "boolean"},
                "limit": {"type": "integer", "description": "1 to 100, default 20."},
            },
        },
    ),
    Tool(
        name="mail_get",
        description=(
            "Read one mail: its headers, its text (HTML converted to text, cut at "
            "20,000 characters) and its attachments with their ids. Does not mark it read."
        ),
        inputSchema={"type": "object", "properties": {"id": _ID}, "required": ["id"]},
    ),
    Tool(
        name="mail_get_attachment",
        description=(
            "Fetch one attachment of a mail (at most 25 MB). It is kept as a file of this "
            "run, whose id the result names: pass that id to attach it elsewhere. A text "
            "attachment's content is also shown, cut at 20,000 characters."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": _ID,
                "attachment_id": {"type": "string", "description": "From mail_get."},
            },
            "required": ["id", "attachment_id"],
        },
    ),
    Tool(
        name="mail_send",
        description="Send a new mail from this mailbox." + _LIMITS,
        inputSchema={
            "type": "object",
            "properties": {
                "to": _ADDRESSES,
                "cc": _ADDRESSES,
                "bcc": _ADDRESSES,
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Plain text."},
                "attachments": _ATTACHMENTS,
            },
            "required": ["to", "subject", "body"],
        },
    ),
    Tool(
        name="mail_reply",
        description=(
            "Reply to a mail, in its thread, quoting it. `reply_all` also answers "
            "everyone else it was sent to. The original is then marked answered and "
            "read." + _LIMITS
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": _ID,
                "body": {"type": "string", "description": "Plain text."},
                "reply_all": {"type": "boolean"},
                "attachments": _ATTACHMENTS,
            },
            "required": ["id", "body"],
        },
    ),
    Tool(
        name="mail_draft",
        description=(
            "Save a mail as a draft in the mailbox's Drafts folder -- nothing is sent. "
            "A person reads it, changes it if needed and sends it from their mail "
            "program. With `reply_to` (a mail id) it is a reply in that mail's "
            "thread, quoting it, to whom mail_reply would answer (`reply_all` adds "
            "everyone else); otherwise a new mail to `to`. It always goes to the "
            "mailbox's Drafts folder." + _POP3
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "reply_to": {
                    "type": "string",
                    "description": "The id of the mail this answers (mail_search, mail_get).",
                },
                "reply_all": {"type": "boolean"},
                "to": _ADDRESSES,
                "cc": _ADDRESSES,
                "bcc": _ADDRESSES,
                "subject": {"type": "string", "description": "For a new mail; a reply keeps Re:."},
                "body": {"type": "string", "description": "Plain text."},
                "attachments": _ATTACHMENTS,
            },
            "required": ["body"],
        },
    ),
    Tool(
        name="mail_forward",
        description=(
            "Forward a mail, attached whole, with an optional note above it and any "
            "further files." + _LIMITS
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": _ID,
                "to": _ADDRESSES,
                "cc": _ADDRESSES,
                "body": {"type": "string", "description": "Your note, plain text."},
                "attachments": _ATTACHMENTS,
            },
            "required": ["id", "to"],
        },
    ),
    Tool(
        name="mail_move",
        description="Move a mail to another folder, not to the trash: that is mail_delete." + _POP3,
        inputSchema={
            "type": "object",
            "properties": {"id": _ID, "folder": {"type": "string"}},
            "required": ["id", "folder"],
        },
    ),
    Tool(
        name="mail_mark_read",
        description="Mark a mail read, or unread with read=false." + _POP3,
        inputSchema={
            "type": "object",
            "properties": {"id": _ID, "read": {"type": "boolean"}},
            "required": ["id"],
        },
    ),
    Tool(
        name="mail_delete",
        description="Delete a mail for good.",
        inputSchema={"type": "object", "properties": {"id": _ID}, "required": ["id"]},
    ),
    Tool(
        name="calendar_list_calendars",
        description=(
            "List the mailbox's calendars that hold events: each one's id (for "
            "`calendarId`), name and whether events may be written to it."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="calendar_list_events",
        description=(
            "List the events between `start` and `end`, earliest first; a recurring "
            "event shows each occurrence in the range. Only `start` reads the 7 days "
            "after it; only `end` reads from now until then (or the 7 days before it, "
            "if it has passed); neither reads the coming 7 days. A range spans at most "
            "366 days. Each event's description is cut at 4,000 characters." + _SHOWN
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": _TIME},
                "end": {"type": "string", "description": _TIME + " Exclusive."},
                "calendarId": {
                    "type": "string",
                    "description": "Only this calendar (from calendar_list_calendars).",
                },
                "text": {
                    "type": "string",
                    "description": "Only events whose title, place or description contains it.",
                },
                "limit": {"type": "integer", "description": "1 to 250, default 50."},
            },
        },
    ),
    Tool(
        name="calendar_get_event",
        description=(
            "Read one event: title, times, place, description (cut at 4,000 "
            "characters), organizer, attendees and their answers, and your own answer." + _SHOWN
        ),
        inputSchema={
            "type": "object",
            "properties": {"eventId": _EVENT_ID},
            "required": ["eventId"],
        },
    ),
    Tool(
        name="calendar_check_free_busy",
        description=(
            "When the mailbox's own calendars are busy between `start` and `end`: "
            "merged busy times, without what the events are (free, cancelled and "
            "declined events do not count). With `duration_minutes`, also the free "
            "gaps at least that long. For other `attendees`, their busy times "
            "(times only) when the calendar server shares them, else "
            '"unknown".' + _SHOWN
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": _TIME},
                "end": {"type": "string", "description": _TIME},
                "attendees": _ADDRESSES,
                "duration_minutes": {
                    "type": "integer",
                    "description": "The length of the meeting to find time for.",
                },
            },
            "required": ["start", "end"],
        },
    ),
    Tool(
        name="calendar_create_event",
        description=(
            "Create an event in `calendarId` (from calendar_list_calendars) or the first "
            "writable calendar. With `attendees` (at most 50) this mailbox is the "
            "organizer and the attendees are invited: the server sends the invitations "
            "when it schedules (the result says whether it did). Two dates make an "
            "all-day event, `end` exclusive." + _SHOWN
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "start": {"type": "string", "description": _TIME},
                "end": {"type": "string", "description": _TIME},
                "attendees": _ADDRESSES,
                "location": {"type": "string"},
                "body": {"type": "string", "description": "The description, plain text."},
                "calendarId": {"type": "string"},
                "timeZone": {
                    "type": "string",
                    "description": (
                        "An IANA zone (Europe/Berlin) for `start` and `end` without "
                        "an offset; default the mailbox's."
                    ),
                },
            },
            "required": ["subject", "start", "end"],
        },
    ),
    Tool(
        name="calendar_update_event",
        description=(
            "Change an event you organize to the state given: `subject`, `start`, `end` "
            "and `attendees` are the full state after the change; new attendees are "
            "invited, and a new time asks everyone again. `current_subject` and "
            "`current_start` must be the event's present ones, `resources` its present "
            "rooms and resources (they stay booked and take the new time), and "
            "`remove_attendees` must name exactly the attendees the change leaves out, as "
            "calendar_get_event shows them; otherwise the call is refused with the current "
            "values. `location` and `body` change only when given. Recurring events "
            "cannot be changed here." + _SHOWN
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "eventId": _EVENT_ID,
                "subject": {"type": "string"},
                "start": {"type": "string", "description": _TIME},
                "end": {"type": "string", "description": _TIME},
                "attendees": {
                    **_ADDRESSES,
                    "description": "Everyone invited after the change; [] for nobody.",
                },
                "remove_attendees": {
                    **_ADDRESSES,
                    "description": "The present attendees the change removes; [] for none.",
                },
                "resources": _RESOURCES,
                "current_subject": {"type": "string", "description": "The title it has now."},
                "current_start": {"type": "string", "description": "The start it has now."},
                "location": {"type": "string"},
                "body": {"type": "string"},
                "comment": {"type": "string", "description": "A note to the attendees."},
            },
            "required": [
                "eventId",
                "subject",
                "start",
                "end",
                "attendees",
                "current_subject",
                "current_start",
                "resources",
            ],
        },
    ),
    Tool(
        name="calendar_cancel_event",
        description=(
            "Cancel an event you organize: it is marked cancelled (never deleted) and "
            "the server tells the attendees and the rooms. `subject`, `start`, `attendees` "
            "and `resources` (its rooms and other resources) must be the event's current "
            "ones, as calendar_get_event shows them; otherwise the call is refused with "
            "the current values. Recurring events cannot be cancelled here."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "eventId": _EVENT_ID,
                "subject": {"type": "string"},
                "start": {"type": "string", "description": _TIME},
                "attendees": _ADDRESSES,
                "resources": _RESOURCES,
                "comment": {"type": "string"},
            },
            "required": ["eventId", "subject", "start", "attendees", "resources"],
        },
    ),
    Tool(
        name="calendar_respond_to_invite",
        description=(
            "Accept, decline or tentatively accept an invitation. `subject`, `start` and "
            "`organizer` must be the event's current ones, as calendar_get_event shows "
            "them; otherwise the call is refused with the current values. A recurring "
            "invitation is answered as a whole, by its series id (the id without the "
            "part after #)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "eventId": _EVENT_ID,
                "response": {"type": "string", "enum": ["accept", "decline", "tentative"]},
                "subject": {"type": "string"},
                "start": {"type": "string", "description": _TIME},
                "organizer": {"type": "string"},
                "comment": {"type": "string"},
            },
            "required": ["eventId", "response", "subject", "start", "organizer"],
        },
    ),
    Tool(
        name="contacts_search",
        description=(
            "Search the mailbox's contacts (read-only) by name, e-mail address, "
            "organization or phone number: at most `limit` of them (1 to 50, default 20), "
            "each with its id (for contacts_get), name, e-mail addresses, phone numbers, "
            "organization, title and postal addresses."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "At most 200 characters."},
                "limit": {"type": "integer", "description": "1 to 50, default 20."},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="contacts_get",
        description=(
            "Read one contact by its id from contacts_search: its fields and its note "
            "(cut at 2,000 characters)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "contactId": {"type": "string", "description": "The id from contacts_search."}
            },
            "required": ["contactId"],
        },
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "mail_list_folders": mail_list_folders,
    "mail_search": mail_search,
    "mail_get": mail_get,
    "mail_get_attachment": mail_get_attachment,
    "mail_send": mail_send,
    "mail_reply": mail_reply,
    "mail_draft": mail_draft,
    "mail_forward": mail_forward,
    "mail_move": mail_move,
    "mail_mark_read": mail_mark_read,
    "mail_delete": mail_delete,
    "calendar_list_calendars": calendar_list_calendars,
    "calendar_list_events": calendar_list_events,
    "calendar_get_event": calendar_get_event,
    "calendar_check_free_busy": calendar_check_free_busy,
    "calendar_create_event": calendar_create_event,
    "calendar_update_event": calendar_update_event,
    "calendar_cancel_event": calendar_cancel_event,
    "calendar_respond_to_invite": calendar_respond_to_invite,
    "contacts_search": contacts_search,
    "contacts_get": contacts_get,
}
