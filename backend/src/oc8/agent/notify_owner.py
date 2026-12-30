"""`notify_owner`: an agent tells its person something, without a run answer.

A scheduled or event-started run has nobody reading its answer as it is
written; its answer lands on the agent's Live tab and waits. A reminder that
has to reach the person ("this reply is due today") goes through the member
notification instead (`oc8.notifications.service.notify`): the bell, push,
and every messenger the person has bound -- the same path a failed run or a
decided approval takes.

Who it reaches is never the model's choice. In this order:

1. a personal department's owner: the agent works for them alone;
2. the person the run acts for (`connections.acting.resolve_acting_person`:
   a chat's member, `on_behalf_of`, the operator, a trigger's creator);
3. the agent managers of the agent's department -- whom a failed run of the
   agent tells (`notifications.events.on_run_failed`). Narrower: oc8 links
   only, the agent's name before the title, and at most 5 a day in total.

Nobody of these: the call is refused. The tenant Assistant is never offered
the tool (`control_tools.offered_tools`): it speaks to its person in the chat
and follows up through its own responsibilities, one mechanism for that.

What the message says is for whoever may see the content of the run
(`data_rights.results`), judged for each person as it is sent. Whoever may not,
and everybody when that cannot be judged, gets one fixed line on every channel
instead (`_without_words`): who wrote, and that access is missing. The agent is
told so, without which data or whom.

What the model writes is untrusted (a mail it read may have written it):

* a link is an oc8 path, or exactly a record link a tool result gave this
  run (the record link registry) on a host a trusted, enabled connection
  declares exactly (`link_seen`). Never anywhere else, not even another
  link on the same host;
* a messenger gets the title, the link and the text with every URL in it
  removed; a messenger not cleared for what the run read
  (`channels.replies.classification_of`), and every one when that is
  restricted, gets a fixed line naming the agent and the path to its Live tab
  instead, never a link the model wrote.
  Push follows the same rule (`notifications.delivery`).

Limits, counted by the core: a title of at most 120 characters, a text of at
most 1,000; 20 notifications per agent and person per UTC day
(`agent.usage_limits`); the same title and text to the same person again
within an hour is not sent twice.

The audit records that a notification went out, to whom and its title -- never
its text; for a personal department's agent not even the title
(`withholds_content_from_trail`). It also names who was told without the
content.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.authz.pdp import UsageLimit
from oc8.channels.replies import classification_of
from oc8.config import get_settings
from oc8.notifications.service import AGENT_MESSAGE, notify

logger = logging.getLogger(__name__)

TOOL = "notify_owner"
MAX_TITLE = 120
MAX_TEXT = 1000
PER_DAY = 20
#: All agent managers together, per agent and UTC day: nobody asked for these.
MANAGERS_PER_DAY = 5
DEDUPE_WINDOW = dt.timedelta(hours=1)
#: One counter per agent and person (`ToolUsageCounter.tool_key`).
_LIMIT = UsageLimit(tools=(TOOL,), max=PER_DAY, per="day")
_MANAGERS_LIMIT = UsageLimit(tools=(TOOL,), max=MANAGERS_PER_DAY, per="day")
_MANAGERS_KEY = f"{TOOL}:managers"
#: An oc8 path: one leading slash, never two (`//host` is another site), no
#: backslash (browsers read it as a slash), no whitespace.
_OC8_PATH = re.compile(r"^/(?![/\\])[^\s\\]*$")
#: Any web address in the model's text, for messengers: removed there. A
#: known scheme counts without `//` too (`http:16909060`, `tel:`, `mailto:`):
#: messengers and markdown renderers link those.
_KNOWN_SCHEME = (
    r"\b(?:https?|ftp|file|tg|mailto|tel|sms|javascript|data|vbscript|ms-[a-z-]+):(?=\S)\S*"
)
_URL_IN_TEXT = re.compile(rf"{_KNOWN_SCHEME}|\b[a-z][a-z0-9+.-]*://\S*|\bwww\.\S+", re.IGNORECASE)
#: Markup a messenger may render around model text (a markdown link, an
#: HTML tag): replaced by fullwidth look-alikes, which nothing renders.
_MARKUP = str.maketrans(
    {"[": "\uff3b", "]": "\uff3d", "(": "\uff08", ")": "\uff09", "<": "\uff1c", ">": "\uff1e"}
)
#: Not in a link: what would end or bend it inside markup or an attribute.
_LINK_FORBIDDEN = frozenset("[]()<>\"'")
_LINK_REMOVED = "[Link in oc8]"
#: Every dot a host name may use: the full stop, the ideographic one
#: (U+3002), and -- before NFKC folds them -- the fullwidth (U+FF0E) and
#: halfwidth ideographic (U+FF61) ones. In messenger and push text EVERY one
#: becomes ONE DOT LEADER (U+2024), whatever surrounds it: it reads as a dot
#: and no messenger makes a host name of it. A title may hold none at all.
_DOTS = re.compile("[.\u3002\uff0e\uff61]")
_DOT_LEADER = "\u2024"
#: A scheme in a title (with `_DOTS`): refused, as a title goes out on
#: every channel. Any `scheme:/`, and the known schemes without a slash.
_SCHEME = re.compile(rf"[a-z][a-z0-9+.-]*:/|{_KNOWN_SCHEME}", re.IGNORECASE)
#: What the agent hears of whoever got the fixed line instead of its words.
_WITHHELD_NOTE = (
    "they lack access to some of the data you read in this run, so they were told only that you "
    "wrote to them. This is no error: do not send it again, and do not pass it on another way."
)

Urgency = Literal["normal", "high"]


class _OverLimit(Exception):
    pass


class NotifyRefused(Exception):
    """A refusal worded for the model: what was wrong and what to do."""


@dataclass(frozen=True)
class Message:
    title: str
    text: str
    link: str
    urgency: Urgency

    @property
    def web_link(self) -> bool:
        return bool(self.link) and not self.link.startswith("/")


@dataclass(frozen=True)
class Audience:
    members: list[uuid.UUID]
    #: Nobody's person: the department's agent managers (the narrow path).
    managers: bool


def _https_host(link: str) -> str | None:
    """The host of a plain https link, or None for anything else (another
    scheme, a login part, a port, a backslash, whitespace)."""
    if "\\" in link or any(c.isspace() for c in link):
        return None
    try:
        parts = urlsplit(link)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return None
    return (parts.hostname or "").lower() or None


def _normal(value: object) -> str:
    """NFKC first, so a fullwidth or compatibility form of a dot, slash or
    letter is checked and defused as the character it shows."""
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def parse(arguments: Mapping[str, Any]) -> Message:
    title = _normal(arguments.get("title"))
    text = _normal(arguments.get("text"))
    link = str(arguments.get("link") or "").strip()
    urgency = str(arguments.get("urgency") or "normal").strip()
    if not title:
        raise NotifyRefused("`title` is required: one line saying what this is about.")
    if len(title) > MAX_TITLE:
        raise NotifyRefused(
            f"`title` is {len(title)} characters; at most {MAX_TITLE}. Shorten it and call again."
        )
    if _SCHEME.search(title) or _DOTS.search(title):
        raise NotifyRefused(
            "`title` must not contain a web address or any dot: write it without dots "
            "(dates as '12 Dec', no 'z.B.', no 'v1.2') and put a link in `link`. Call again."
        )
    if not text:
        raise NotifyRefused("`text` is required: what the person should know or do.")
    if len(text) > MAX_TEXT:
        raise NotifyRefused(
            f"`text` is {len(text)} characters; at most {MAX_TEXT}. Shorten it and call again."
        )
    if link and (
        _LINK_FORBIDDEN.intersection(link) or not (_OC8_PATH.match(link) or _https_host(link))
    ):
        raise NotifyRefused(
            "`link` must be an oc8 path starting with one '/', or an https link to the "
            "record in a system you are connected to (e.g. the mail); leave it out when "
            "you have none."
        )
    if urgency == "normal":
        return Message(title=title, text=text, link=link, urgency="normal")
    if urgency == "high":
        return Message(title=title, text=text, link=link, urgency="high")
    raise NotifyRefused('`urgency` must be "normal" or "high".')


async def trusted_hosts(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
) -> frozenset[str]:
    """The exact hosts where the run's trusted connections show their own
    records: every tool key assigned to the agent
    (`oc8.guardrails.runtime.assigned_policies`), whose capa
    is of a trusted tier (`capas.loader.TRUSTED`), read off its manifest's
    `record_url.native_url_hosts` -- plain host entries only, never a
    wildcard (`*.`) or a host/path entry, which can cover user content."""
    from oc8.capas.discovery import find_plugin, resolve_tool_pack_connection
    from oc8.capas.loader import TRUSTED
    from oc8.connections.tool_connection import not_retired
    from oc8.guardrails.runtime import assigned_policies

    policies = assigned_policies(frame, narrowing)
    keys = sorted(key for key, policy in policies.items() if policy.enabled)
    if not keys:
        return frozenset()
    rows = (
        await db.execute(
            select(m.McpConnection).where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name.in_(keys),
                m.McpConnection.credential_id.is_(None),
                not_retired(),
            )
        )
    ).scalars()
    hosts: set[str] = set()
    for row in rows:
        cfg = row.config if isinstance(row.config, dict) else {}
        plugin = str(cfg.get("_plugin_name", ""))
        found = find_plugin(plugin) if plugin else None
        if found is None or found.trust not in TRUSTED:
            continue
        declared = resolve_tool_pack_connection(plugin, str(cfg.get("_connection_key", "")))
        if declared is None or declared.record_url is None:
            continue
        hosts.update(
            entry.lower()
            for entry in declared.record_url.native_url_hosts
            if "*" not in entry and "/" not in entry
        )
    return frozenset(hosts)


async def link_seen(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run: m.AgentRun | None,
    url: str,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
) -> bool:
    """Whether `url` is a record link this run was given AND one a trusted
    connection it holds stands behind. Both:

    * a tool result already gave this run exactly that target -- issued into
      the record link registry under the run's scope
      (`records.links.enrich_and_remember`, e.g. a mail's webLink), compared
      by `registry.canonical`; not another link on the same host;
    * its host is one a trusted, enabled connection declares, exactly
      (`trusted_hosts`). The registry does not record which connection
      issued a row, so this is what keeps a link an untrusted capa's tool
      returned from counting."""
    from oc8.records.registry import host_of, link_scope, verified_links

    if run is None:
        return False
    if host_of(url) not in await trusted_hosts(
        db, tenant_id=tenant_id, frame=frame, narrowing=narrowing
    ):
        return False
    scope = await link_scope(db, run=run)
    return url in await verified_links(db, tenant_id=tenant_id, scope=scope, urls=[url])


async def recipients(db: AsyncSession, *, agent: m.Agent, run: m.AgentRun | None) -> Audience:
    """Whom this agent's notification reaches; no members when nobody."""
    from oc8.connections.acting import resolve_acting_person
    from oc8.departments.personal import live_department_owner
    from oc8.notifications.events import seat_holders

    owner = await live_department_owner(db, agent.id)
    if owner is not None:
        return Audience([owner], managers=False)
    if run is not None:
        person = (await resolve_acting_person(db, run)).member_id
        if person is not None:
            return Audience([person], managers=False)
    managers = await seat_holders(
        db, tenant_id=agent.tenant_id, department_id=agent.department_id, agent_manage=True
    )
    return Audience(managers, managers=True)


def _subject(agent_id: uuid.UUID, message: Message) -> uuid.UUID:
    """A notification's `subject_id`: one per agent, title and text, so the same
    message is one row and a different one is its own. Keyed, as the bell hands
    it out: whoever may not read the words cannot try guesses against it."""
    key = hashlib.sha256(b"oc8-notify-owner\0" + get_settings().jwt_secret.encode()).digest()
    said = f"{agent_id}\x00{message.title}\x00{message.text}".encode()
    return uuid.UUID(bytes=hmac.new(key, said, hashlib.sha256).digest()[:16], version=5)


async def _may_not_read(
    db: AsyncSession, *, run: m.AgentRun | None, members: list[uuid.UUID]
) -> list[uuid.UUID]:
    """Those of `members` who may not see the content of `run`: what it tells
    may be from anything it read. Whoever cannot be judged is one of them."""
    from oc8.data_rights import results

    if run is None:
        return []
    withheld: list[uuid.UUID] = []
    for member_id in members:
        try:
            async with db.begin_nested():
                hidden = bool(await results.hidden_among(db, [run.id], member_id=member_id))
        except Exception:
            logger.warning(
                "run %s: could not tell whether a person may read its message",
                run.id,
                exc_info=True,
            )
            hidden = True
        if hidden:
            withheld.append(member_id)
    return withheld


async def _without_words(
    db: AsyncSession,
    *,
    agent: m.Agent,
    run: m.AgentRun | None,
    subject: uuid.UUID,
    members: list[uuid.UUID],
) -> None:
    """Tell `members` that the agent wrote and that they lack the access to read
    it: nothing the model chose, not even how urgent it is, and the same line on
    every channel. The Live tab it opens withholds the run's content as well."""
    title = (f"{agent.name} wrote to you", f"{agent.name} hat dir geschrieben")
    body = (
        "You can't read the message: you don't have access to the data behind it.",
        "Du kannst die Nachricht nicht lesen: "
        "Dir fehlt der Zugriff auf die Daten, auf denen sie beruht.",
    )
    link = f"/agents/{agent.id}?tab=live"
    line = f"{title[1]}\n{body[1]}\n{_absolute(link)}"
    await notify(
        db,
        tenant_id=agent.tenant_id,
        member_ids=members,
        kind=AGENT_MESSAGE,
        subject_id=subject,
        title=title,
        body=body,
        link=link,
        classification="internal",
        messenger_text=line,
        neutral_text=line,
        run_id=run.id if run is not None else None,
    )


async def _sent_lately(
    db: AsyncSession, *, member_ids: list[uuid.UUID], subject: uuid.UUID, now: dt.datetime
) -> bool:
    found = await db.scalar(
        select(m.MemberNotification.id)
        .where(
            m.MemberNotification.member_id.in_(member_ids),
            m.MemberNotification.kind == AGENT_MESSAGE,
            m.MemberNotification.subject_id == subject,
            m.MemberNotification.created_at >= now - DEDUPE_WINDOW,
        )
        .limit(1)
    )
    return found is not None


def _absolute(path: str) -> str:
    return get_settings().frontend_base_url.rstrip("/") + path


def defused(text: str) -> str:
    """Model-written text for a messenger or push, after NFKC: every web
    address removed, and every dot turned into a dot leader, so no chat app
    links (or previews) a host the model wrote. The bell shows the text as
    it is: it links nothing."""
    text = unicodedata.normalize("NFKC", text)
    # Markup first, so the placeholder's own brackets stay as they are.
    text = _URL_IN_TEXT.sub(_LINK_REMOVED, text.translate(_MARKUP))
    return _DOTS.sub(_DOT_LEADER, text)


async def _take(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    audience: Audience,
    now: dt.datetime,
) -> None:
    """Count this notification, all or none; raise when a limit is full."""
    from oc8.agent.usage_limits import take

    counters = (
        [(_MANAGERS_KEY, _MANAGERS_LIMIT)]
        if audience.managers
        else [(f"{TOOL}:{member_id}", _LIMIT) for member_id in audience.members]
    )
    try:
        # A person over the limit sends nothing, and the others' counts are
        # given back with the savepoint.
        async with db.begin_nested():
            for key, limit in counters:
                if not await take(
                    db, tenant_id=tenant_id, agent_id=agent.id, tool_key=key, limit=limit, now=now
                ):
                    raise _OverLimit
    except _OverLimit:
        if audience.managers:
            raise NotifyRefused(
                f"Daily limit of {MANAGERS_PER_DAY} notifications to this agent's managers "
                "reached; it resets at 00:00 UTC. Nothing was sent; put it in your answer and "
                "do not retry now."
            ) from None
        raise NotifyRefused(
            f"Daily limit of {PER_DAY} notifications to this person reached; it resets at "
            "00:00 UTC. Nothing was sent. Put the rest in your answer or in one summary "
            "tomorrow; do not retry now."
        ) from None


async def send(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    run: m.AgentRun | None,
    arguments: Mapping[str, Any],
    originating_operator: str | None,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
) -> str:
    """Deliver one notification; the model's tool result. Raises
    `NotifyRefused` with the reason when nothing was sent. `frame` and
    `narrowing` are the run's: they say which connections stand behind a link."""
    from oc8.departments.personal import withholds_content_from_trail

    if agent.is_tenant_assistant:
        raise NotifyRefused(
            "notify_owner is not available to Oscar; answer the person in the chat."
        )
    message = parse(arguments)
    audience = await recipients(db, agent=agent, run=run)
    if not audience.members:
        raise NotifyRefused(
            "Nobody to notify: this agent works for no person and its department has no "
            "agent manager. Put the message in your answer instead; do not retry."
        )
    if message.web_link:
        if audience.managers:
            raise NotifyRefused(
                "This agent works for no person, so its notifications go to its managers and "
                "may link only to an oc8 path. Leave `link` out or give an oc8 path."
            )
        if not await link_seen(
            db,
            tenant_id=tenant_id,
            run=run,
            url=message.link,
            frame=frame,
            narrowing=narrowing,
        ):
            raise NotifyRefused(
                "`link` may be an oc8 path, or a record's link exactly as a tool gave it to "
                "you in this run (e.g. a mail's webLink); this one was not. Leave it out or "
                "use that link."
            )
    now = dt.datetime.now(dt.UTC)
    subject = _subject(agent.id, message)
    unread = await _may_not_read(db, run=run, members=audience.members)
    readers = [mid for mid in audience.members if mid not in unread]
    # How whoever got no words was told, for the agent.
    note = ""
    if unread and readers:
        note = f" To some, not all of them, it went without its content: {_WITHHELD_NOTE}"
    elif unread:
        note = f" It went without its content: {_WITHHELD_NOTE}"
    if await _sent_lately(db, member_ids=audience.members, subject=subject, now=now):
        return (
            "Already sent: the same title and text went to this person within the last "
            f"hour. Nothing was sent again; carry on.{note}"
        )
    await _take(db, tenant_id=tenant_id, agent=agent, audience=audience, now=now)

    named = f"{agent.name}: {message.title}" if audience.managers else message.title
    title: tuple[str, str] = (
        (f"Urgent: {named}", f"Dringend: {named}") if message.urgency == "high" else (named, named)
    )
    # The bell keeps the link as written, on a line of its own; it opens oc8
    # paths only, so a web link's row opens the agent's Live tab.
    body = f"{message.text}\n\n{message.link}" if message.web_link else message.text
    live_tab = f"/agents/{agent.id}?tab=live"
    bell_link = message.link if message.link.startswith("/") else live_tab
    # The model's words are as sensitive as a reply of the run. Without a run nobody can
    # tell what they quote.
    classification = await classification_of(db, run) if run is not None else "restricted"
    # Fixed words and the agent's name, which a person gave it: nothing the
    # model wrote, so not its oc8 path either: a search in one can say it all.
    # What a messenger below the content, and push above its ceiling, are sent;
    # restricted content is above every channel.
    neutral = f"{agent.name}: Eine Nachricht wartet in oc8.\n{_absolute(live_tab)}"
    shown_link = message.link if message.web_link else _absolute(bell_link)
    full = f"{title[1]}\n{shown_link}\n{defused(message.text)}"
    await notify(
        db,
        tenant_id=tenant_id,
        member_ids=readers,
        kind=AGENT_MESSAGE,
        subject_id=subject,
        title=title,
        body=(body, body),
        link=bell_link,
        classification=classification,
        messenger_text=full,
        neutral_text=neutral,
        neutral_link=live_tab,
        push_body=defused(message.text),
        run_id=run.id if run is not None else None,
    )
    await _without_words(db, agent=agent, run=run, subject=subject, members=unread)
    withheld = await withholds_content_from_trail(db, agent.id)
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="agent",
        actor_id=agent.id,
        category="human_loop",
        action="agent.notified_person",
        resource={
            "agent_id": str(agent.id),
            "member_ids": [str(mid) for mid in audience.members],
            **({"withheld_member_ids": [str(mid) for mid in unread]} if unread else {}),
            "managers": audience.managers,
            "urgency": message.urgency,
            **({} if withheld else {"title": message.title}),
            **({"run_id": str(run.id)} if run is not None else {}),
        },
        originating_operator=originating_operator,
    )
    who = f"{len(audience.members)} agent manager(s)" if audience.managers else "the person"
    if not readers:
        return f"Sent to {who} without its content: {_WITHHELD_NOTE}"
    return f"Sent to {who}: in their oc8 notifications and on their bound messengers.{note}"
