"""The main conversation: the one chat with Oscar every member has for good, on the web and on
their messengers.

An ordinary chat (`kind="chat"`, with branches, files and pins) that is marked, not a Live
timeline. It starts empty; no older chat becomes it. It is not deleted, renamed, pinned,
moved into a project or made temporary while its member is here (`MainSessionKept`), and goes
when they are offboarded
(`copilot.profile.delete_main_conversation`)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import OSCAR_NAME

#: How long a direct-access grant given in it lasts. It is never deleted, so "for this
#: conversation" would be for good.
MAIN_GRANT_TTL: Final = dt.timedelta(hours=24)
#: How long a "no" to an offered system counts in it, for the same reason.
MAIN_DECLINE_TTL: Final = dt.timedelta(hours=24)
#: How long after a hint to set up an agent it brings none.
MAIN_SUGGEST_AGAIN_AFTER: Final = dt.timedelta(days=30)


class MainSessionKept(ValueError):
    """The main conversation stays as it is: not deleted, renamed, pinned or moved."""


class MemberGone(LookupError):
    """The member was removed meanwhile: nothing is made for them."""


def refuse_if_main(session: m.ChatSession, what: str) -> None:
    if session.main:
        raise MainSessionKept(f"the main conversation cannot {what}")


async def get_or_create_main_session(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, assistant_id: uuid.UUID
) -> m.ChatSession:
    """The member's main conversation, created on first use. Safe when the web and a messenger
    come first at once. Flush-only."""
    stmt = select(m.ChatSession).where(
        m.ChatSession.tenant_id == tenant_id,
        m.ChatSession.member_id == member_id,
        m.ChatSession.main.is_(True),
    )
    session = (await db.execute(stmt)).scalar_one_or_none()
    if session is None:
        # Against a removal under way, which deletes the one there is and must not miss this.
        here = select(m.OrgMember.id).where(
            m.OrgMember.id == member_id, m.OrgMember.deleted_at.is_(None)
        )
        if await db.scalar(here.with_for_update(read=True)) is None:
            raise MemberGone("the member was removed")
        session = m.ChatSession(
            tenant_id=tenant_id,
            agent_id=assistant_id,
            member_id=member_id,
            main=True,
            # For readers that show titles as they are; the web app has its own. With one,
            # the first message does not name the chat either (`chat.titles`).
            title=OSCAR_NAME,
        )
        try:
            async with db.begin_nested():
                db.add(session)
                await db.flush()
        except IntegrityError:
            # Another door created it first (uq_chat_session_main).
            session = (await db.execute(stmt)).scalar_one()
    if session.agent_id != assistant_id:
        # The tenant's Assistant was replaced: the conversation is with the one there is.
        # Its next turn opens a task of that one.
        session.agent_id = assistant_id
        session.task_id = None
        await db.flush()
    return session
