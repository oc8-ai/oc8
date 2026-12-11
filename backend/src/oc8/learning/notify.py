"""Telling an agent's editors what it learned.

Two kinds: `agent_learned` for a lesson applied at once, and
`agent_lesson_proposed` for a control lesson waiting for a person's
"Übernehmen" / "Verwerfen". Both go to the people who may edit the agent (the
rule `authorize_agent_write` applies, `guardrails.card_rule.may_edit_agent`);
for the Copilot, whose lessons are one person's own notes, to that person
alone. Never to whoever's chat produced the lesson, unless they are an editor.

One notification per agent and kind per `LEARNED_NOTIFY_WINDOW`: a member who
was told within the window is not told again (and an older unread row is
refreshed by `notify`, which collapses per member, kind and subject).

Runs in the reflection background job, inside a SAVEPOINT: a failure here is
logged and never undoes or fails the lesson.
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

_BODY_CHARS = 200


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _BODY_CHARS else text[: _BODY_CHARS - 1] + "…"


async def lesson_recipients(
    db: AsyncSession, *, agent: m.Agent, member_id: uuid.UUID | None
) -> list[uuid.UUID]:
    """Live members who may edit `agent`; for the Copilot only the lesson's
    own person. The person behind a shared lesson is not singled out."""
    from oc8.guardrails.card_rule import may_edit_agent

    if agent.is_tenant_assistant:
        if member_id is None:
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
        if await may_edit_agent(
            db, member_id=member.id, agent=agent, token_role=member.last_token_role
        )
    ]


async def _not_yet_told(
    db: AsyncSession, *, agent: m.Agent, kind: str, member_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    if not member_ids:
        return []
    since = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=LEARNED_NOTIFY_WINDOW)
    n = m.MemberNotification
    told = set(
        (
            await db.execute(
                select(n.member_id).where(
                    n.tenant_id == agent.tenant_id,
                    n.kind == kind,
                    n.subject_id == agent.id,
                    n.member_id.in_(member_ids),
                    n.created_at >= since,
                )
            )
        ).scalars()
    )
    return [mid for mid in member_ids if mid not in told]


async def _tell(
    db: AsyncSession,
    *,
    kind: NotificationKind,
    title: Localized,
    agent: m.Agent,
    record: m.MemoryRecord,
    member_id: uuid.UUID | None,
) -> None:
    async def _hook() -> None:
        members = await lesson_recipients(db, agent=agent, member_id=member_id)
        members = await _not_yet_told(db, agent=agent, kind=kind, member_ids=members)
        lesson = _short(record.content)
        await notify(
            db,
            tenant_id=agent.tenant_id,
            member_ids=members,
            kind=kind,
            subject_id=agent.id,
            title=title,
            body=(lesson, lesson),
            link=f"/agents/{agent.id}?tab=memory",
            classification="internal",
            messenger=False,
        )

    await _guarded(db, f"lesson {record.id}", _hook)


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
            f"{agent.name} proposes a new lesson",
            f"{agent.name} schlägt eine neue Lehre vor",
        ),
        agent=agent,
        record=record,
        member_id=member_id,
    )
