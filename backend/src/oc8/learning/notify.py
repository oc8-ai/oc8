"""Telling an agent's editors what it learned.

Three kinds: `agent_learned` for a lesson applied at once,
`agent_lesson_proposed` for a control lesson waiting for a person's
"Übernehmen" / "Verwerfen", and `agent_rule_suggested` for a rule suggestion
from approvals (`learning.rule_suggestions`). All go to the people who may
edit the agent (the rule `authorize_agent_write` applies,
`guardrails.card_rule.may_edit_agent`);
for the Copilot, whose lessons are one person's own notes, to that person
alone. Never to whoever's chat produced the lesson, unless they are an editor.

One notification per agent and kind per `LEARNED_NOTIFY_WINDOW`: a member with an
unread one within the window is not told again (an older unread row is
refreshed by `notify`; a read one never silences a new notification).

Runs in the reflection (or rule-signal) background job, inside a SAVEPOINT:
a failure here is logged and never undoes or fails the lesson or suggestion.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.notifications.events import _guarded
from oc8.notifications.service import Localized, NotificationKind, notify

#: Seconds in which one agent tells one member about one kind only once.
LEARNED_NOTIFY_WINDOW = 600

#: Where the Copilot's lessons live: the person's own notes, in the work
#: panel's Notes tab (`routes/oscar.tsx`, search `work`). The agent's
#: memory tab hides member notes and is closed to people who may not edit it.
COPILOT_NOTES_LINK = "/oscar?work=notes"


def lesson_link(agent: m.Agent) -> str:
    """Where a lesson of `agent` is seen: the Copilot's in the person's own
    notes, any other agent's in its memory tab."""
    if agent.is_tenant_assistant:
        return COPILOT_NOTES_LINK
    return f"/agents/{agent.id}?tab=memory"


async def lesson_recipients(
    db: AsyncSession,
    *,
    agent: m.Agent,
    member_id: uuid.UUID | None,
    exclude: frozenset[uuid.UUID] = frozenset(),
) -> list[uuid.UUID]:
    """Live members who may edit `agent`, minus `exclude` (checked first, so
    nobody already told costs an authority lookup); for the Copilot only the
    lesson's own person. The person behind a shared lesson is not singled out."""
    from oc8.guardrails.card_rule import may_edit_agent

    if agent.is_tenant_assistant:
        if member_id is None or member_id in exclude:
            return []
        live = await db.scalar(
            select(m.OrgMember.id).where(
                m.OrgMember.id == member_id,
                m.OrgMember.tenant_id == agent.tenant_id,
                m.OrgMember.deleted_at.is_(None),
            )
        )
        return [live] if live is not None else []
    if agent.deleted_at is not None:
        return []
    members = (
        await db.execute(
            select(m.OrgMember)
            .where(m.OrgMember.tenant_id == agent.tenant_id, m.OrgMember.deleted_at.is_(None))
            .order_by(m.OrgMember.id)
        )
    ).scalars()
    return [
        member.id
        for member in list(members)
        if member.id not in exclude
        and await may_edit_agent(
            db, member_id=member.id, agent=agent, token_role=member.last_token_role
        )
    ]


async def _already_told(db: AsyncSession, *, agent: m.Agent, kind: str) -> frozenset[uuid.UUID]:
    """Members with an UNREAD row of `kind` for this agent made within the
    window: they are not pushed again (a read row never silences a new one)."""
    since = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=LEARNED_NOTIFY_WINDOW)
    n = m.MemberNotification
    return frozenset(
        (
            await db.execute(
                select(n.member_id).where(
                    n.tenant_id == agent.tenant_id,
                    n.kind == kind,
                    n.subject_id == agent.id,
                    n.read_at.is_(None),
                    n.created_at >= since,
                )
            )
        ).scalars()
    )


async def _tell_editors(
    db: AsyncSession,
    *,
    kind: NotificationKind,
    title: Localized,
    body: Localized,
    link: str,
    agent: m.Agent,
    label: str,
    member_id: uuid.UUID | None = None,
    suggestion: m.RuleSuggestion | None = None,
) -> None:
    """Tell the agent's editors (`lesson_recipients`) about `kind`, once per
    window (`_already_told`); `label` names it in the log. Of a `suggestion`
    only those who may see it (`rule_suggestions.visible_to`). In a SAVEPOINT: a
    failure is logged and never undoes the caller's work."""

    async def _hook() -> None:
        told = await _already_told(db, agent=agent, kind=kind)
        members = await lesson_recipients(db, agent=agent, member_id=member_id, exclude=told)
        if suggestion is not None:
            from oc8.learning.rule_suggestions import visible_to

            members = [one for one in members if await visible_to(db, [suggestion], member_id=one)]
        await notify(
            db,
            tenant_id=agent.tenant_id,
            member_ids=members,
            kind=kind,
            subject_id=agent.id,
            title=title,
            body=body,
            link=link,
            classification="confidential",
            neutral_text=title[1],
            messenger=False,
        )

    await _guarded(db, label, _hook)


async def _tell(
    db: AsyncSession,
    *,
    kind: NotificationKind,
    title: Localized,
    agent: m.Agent,
    record: m.MemoryRecord,
    member_id: uuid.UUID | None,
) -> None:
    # The lesson itself never travels: not in the row (the bell outlives the
    # right to edit), not in push. It lives in the access-checked memory tab
    # (the Copilot's: the person's notes) the link opens.
    body: Localized = (
        (
            "Open your notes in Oscar's work panel to see it.",
            "Öffne deine Notizen im Arbeitsbereich von Oscar, um sie anzusehen.",
        )
        if agent.is_tenant_assistant
        else (
            f"Open {agent.name}'s memory to see it.",
            f"Öffne das Gedächtnis von {agent.name}, um sie anzusehen.",
        )
    )
    await _tell_editors(
        db,
        kind=kind,
        title=title,
        body=body,
        link=lesson_link(agent),
        agent=agent,
        label=f"lesson {record.id}",
        member_id=member_id,
    )


async def announce_learned(
    db: AsyncSession, *, agent: m.Agent, record: m.MemoryRecord, member_id: uuid.UUID | None
) -> None:
    await _tell(
        db,
        kind="agent_learned",
        title=(f"{agent.name} learned something", f"{agent.name} hat etwas gelernt"),
        agent=agent,
        record=record,
        member_id=member_id,
    )


async def announce_proposed(
    db: AsyncSession, *, agent: m.Agent, record: m.MemoryRecord, member_id: uuid.UUID | None
) -> None:
    await _tell(
        db,
        kind="agent_lesson_proposed",
        title=(
            f"{agent.name} wants to learn something",
            f"{agent.name} möchte etwas dazulernen",
        ),
        agent=agent,
        record=record,
        member_id=member_id,
    )


async def announce_rule_suggestion(
    db: AsyncSession, *, agent: m.Agent, suggestion: m.RuleSuggestion
) -> None:
    """A rule suggestion was made (`learning.rule_suggestions`): tell the
    agent's editors who may see it -- the only people who can accept it. Neither the
    rule, its bound nor any approved value travels; the link opens the
    access-checked "Tools & Zugriff" tab. The Copilot gets none (nobody edits
    its rules, and it makes no suggestions)."""
    await _tell_editors(
        db,
        kind="agent_rule_suggested",
        title=(
            f"{agent.name} could do something on its own",
            f"{agent.name} könnte etwas selbstständig erledigen",
        ),
        body=(
            f"Open {agent.name}'s Tools & Access to see the suggestion.",
            f"Öffne „Tools & Zugriff“ von {agent.name}, um den Vorschlag zu sehen.",
        ),
        link=f"/agents/{agent.id}?tab=guardrails",
        agent=agent,
        label=f"rule suggestion {suggestion.id}",
        suggestion=suggestion,
    )
