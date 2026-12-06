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
   agent tells (`notifications.events.on_run_failed`).

Nobody of these: the call is refused. The tenant Assistant is never offered
the tool (`control_tools.offered_tools`): it speaks to its person in the chat
and follows up through its own responsibilities, one mechanism for that.

Limits, counted by the core: a title of at most 120 characters, a text of at
most 1,000, a link that is an http(s) URL or an oc8 path; 20 notifications per
agent and person per UTC day (`agent.usage_limits`); the same title and text
to the same person again within an hour is not sent twice.

The audit records that a notification went out, to whom and its title -- never
its text; for a personal department's agent not even the title
(`withholds_content_from_trail`).
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.authz.pdp import UsageLimit
from oc8.notifications.service import AGENT_MESSAGE, notify

TOOL = "notify_owner"
MAX_TITLE = 120
MAX_TEXT = 1000
PER_DAY = 20
DEDUPE_WINDOW = dt.timedelta(hours=1)
#: One counter per agent and person (`ToolUsageCounter.tool_key`).
_LIMIT = UsageLimit(tools=(TOOL,), max=PER_DAY, per="day")
#: An oc8 path: one leading slash, never two (`//host` is another site).
_OC8_PATH = re.compile(r"^/(?![/\\])\S*$")
_WEB_URL = re.compile(r"^https?://[^\s/?#]+\S*$", re.IGNORECASE)
#: Namespace of a notification's `subject_id`: one per agent, title and text,
#: so the same message is one row and a different one is its own.
_SUBJECT_NS = uuid.UUID("6b0d2f1e-5a3c-4d8e-9f71-2c4b8a9e0d13")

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


def parse(arguments: Mapping[str, Any]) -> Message:
    title = str(arguments.get("title") or "").strip()
    text = str(arguments.get("text") or "").strip()
    link = str(arguments.get("link") or "").strip()
    urgency = str(arguments.get("urgency") or "normal").strip()
    if not title:
        raise NotifyRefused("`title` is required: one line saying what this is about.")
    if len(title) > MAX_TITLE:
        raise NotifyRefused(
            f"`title` is {len(title)} characters; at most {MAX_TITLE}. Shorten it and call again."
        )
    if not text:
        raise NotifyRefused("`text` is required: what the person should know or do.")
    if len(text) > MAX_TEXT:
        raise NotifyRefused(
            f"`text` is {len(text)} characters; at most {MAX_TEXT}. Shorten it and call again."
        )
    if link and not (_OC8_PATH.match(link) or _WEB_URL.match(link)):
        raise NotifyRefused(
            "`link` must be an http(s) URL or an oc8 path starting with one '/'; "
            "leave it out when you have none."
        )
    if urgency not in ("normal", "high"):
        raise NotifyRefused('`urgency` must be "normal" or "high".')
    return Message(title=title, text=text, link=link, urgency=urgency)  # type: ignore[arg-type]


async def recipients(
    db: AsyncSession, *, agent: m.Agent, run: m.AgentRun | None
) -> list[uuid.UUID]:
    """The members this agent's notification reaches; empty when nobody."""
    from oc8.connections.acting import resolve_acting_person
    from oc8.departments.personal import live_department_owner
    from oc8.notifications.events import seat_holders

    owner = await live_department_owner(db, agent.id)
    if owner is not None:
        return [owner]
    if run is not None:
        person = (await resolve_acting_person(db, run)).member_id
        if person is not None:
            return [person]
    return await seat_holders(
        db, tenant_id=agent.tenant_id, department_id=agent.department_id, agent_manage=True
    )


def _subject(agent_id: uuid.UUID, message: Message) -> uuid.UUID:
    return uuid.uuid5(_SUBJECT_NS, f"{agent_id}\x00{message.title}\x00{message.text}")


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


def _absolute(link: str) -> str:
    if not link.startswith("/"):
        return link
    from oc8.config import get_settings

    return get_settings().frontend_base_url.rstrip("/") + link


def _bell_link(agent: m.Agent, link: str) -> str:
    """The bell opens oc8 paths only; a web link goes into the text."""
    return link if link.startswith("/") else f"/agents/{agent.id}?tab=live"


async def send(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    run: m.AgentRun | None,
    arguments: Mapping[str, Any],
    originating_operator: str | None,
) -> str:
    """Deliver one notification; the model's tool result. Raises
    `NotifyRefused` with the reason when nothing was sent."""
    from oc8.agent.usage_limits import take
    from oc8.departments.personal import withholds_content_from_trail

    if agent.is_tenant_assistant:
        raise NotifyRefused(
            "notify_owner is not available to the Assistant; answer the person in the chat."
        )
    message = parse(arguments)
    members = await recipients(db, agent=agent, run=run)
    if not members:
        raise NotifyRefused(
            "Nobody to notify: this agent works for no person and its department has no "
            "agent manager. Put the message in your answer instead; do not retry."
        )
    now = dt.datetime.now(dt.UTC)
    subject = _subject(agent.id, message)
    if await _sent_lately(db, member_ids=members, subject=subject, now=now):
        return (
            "Already sent: the same title and text went to this person within the last "
            "hour. Nothing was sent again; carry on."
        )
    # All or none: a person over the limit sends nothing, and the others'
    # counts are given back with the savepoint.
    try:
        async with db.begin_nested():
            for member_id in members:
                if not await take(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    tool_key=f"{TOOL}:{member_id}",
                    limit=_LIMIT,
                    now=now,
                ):
                    raise _OverLimit
    except _OverLimit:
        raise NotifyRefused(
            f"Daily limit of {PER_DAY} notifications to this person reached; it resets at "
            "00:00 UTC. Nothing was sent. Put the rest in your answer or in one summary "
            "tomorrow; do not retry now."
        ) from None
    web_link = message.link and not message.link.startswith("/")
    body = f"{message.text}\n{message.link}" if web_link else message.text
    title: tuple[str, str] = (
        (f"Urgent: {message.title}", f"Dringend: {message.title}")
        if message.urgency == "high"
        else (message.title, message.title)
    )
    restricted = bool(run is not None and (run.context or {}).get("contains_restricted"))
    # A messenger has no oc8 to resolve a path against: it gets the full URL.
    outside = _absolute(message.link)
    head = f"{title[1]}\n{outside}" if outside else title[1]
    await notify(
        db,
        tenant_id=tenant_id,
        member_ids=members,
        kind=AGENT_MESSAGE,
        subject_id=subject,
        title=title,
        body=(body, body),
        link=_bell_link(agent, message.link),
        classification="restricted" if restricted else "internal",
        messenger_text=f"{head}\n{message.text}",
        public_text=head,
    )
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
            "member_ids": [str(mid) for mid in members],
            "urgency": message.urgency,
            **({} if withheld else {"title": message.title}),
            **({"run_id": str(run.id)} if run is not None else {}),
        },
        originating_operator=originating_operator,
    )
    who = "the person" if len(members) == 1 else f"{len(members)} agent managers"
    return f"Sent to {who}: in their oc8 notifications and on their bound messengers."
