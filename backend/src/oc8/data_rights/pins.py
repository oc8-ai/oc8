"""What a chat turn's pins bring into it: `chat.context.manifest` copies the
text of what is pinned to the turn, its chat or its project, so the run holds
what the pinned work held.

A chat with Oscar is its member's alone (`copilot.privacy`), and so is a card,
a run, a responsibility or a file of it. A run of another agent that quotes one
holds that member's own data, like what their own login read: an entry
`oc8/oscar:member:<id>`. Oscar's own runs need none, and pass none on to the
work he delegates, which is seen like any other of that agent."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.ids import uuid_or_none

OSCAR_SYSTEM: Final = "oc8/oscar"
#: The member of what nobody can be told from: nobody sees what quotes it.
_NOBODY: Final = uuid.UUID(int=0)


@dataclass
class Pinned:
    """The runs whose text the pins quote, and entries of their own."""

    runs: set[uuid.UUID] = field(default_factory=set)
    entries: set[str] = field(default_factory=set)


def _ids(manifest: object) -> dict[str, set[uuid.UUID]]:
    found: dict[str, set[uuid.UUID]] = {}
    for entry in manifest if isinstance(manifest, list) else []:
        if isinstance(entry, Mapping) and (named := uuid_or_none(entry.get("id"))) is not None:
            found.setdefault(str(entry.get("kind")), set()).add(named)
    return found


async def told_by_pins(db: AsyncSession, run: m.AgentRun) -> Pinned:
    """What the manifest of the turn `run` answers quotes."""
    from oc8.copilot.privacy import (
        oscar_agent_ids,
        oscar_run_members,
        oscar_session_members,
        oscar_task_members,
    )
    from oc8.data_rights.touched import entries_of
    from oc8.runtime.approval_resume import run_of_approval

    context: Mapping[str, Any] = run.context if isinstance(run.context, Mapping) else {}
    pins = _ids(context.get("context_manifest"))
    pinned = Pinned(runs=set(pins.get("run", ())))
    if not pins:
        return pinned
    tenant = run.tenant_id
    chats = set(pins.get("chat_session", ()))
    #: Members of what is Oscar's, None where nobody can tell.
    owners: set[uuid.UUID | None] = set()

    for file in await db.scalars(
        select(m.FileAttachment).where(
            m.FileAttachment.id.in_(pins.get("file", ())), m.FileAttachment.tenant_id == tenant
        )
    ):
        pinned.entries |= entries_of(file.data_rights)
        if file.owner_type == "agent_run":
            pinned.runs.add(file.owner_id)
        elif file.owner_type == "chat_message":
            message = await db.get(m.ChatMessage, file.owner_id)
            # Not sent yet: the upload names its chat.
            chats.add(message.session_id if message is not None else file.owner_id)

    oscar = set(await db.scalars(oscar_agent_ids()))
    for card in await db.scalars(
        select(m.ApprovalRequest).where(
            m.ApprovalRequest.id.in_(pins.get("approval", ())),
            m.ApprovalRequest.tenant_id == tenant,
        )
    ):
        payload = card.payload or {}
        raised_by = await run_of_approval(db, card)
        named = raised_by.id if raised_by is not None else uuid_or_none(payload.get("run_id"))
        direct = payload.get("direct_access")
        if isinstance(direct, Mapping):
            chat = uuid_or_none(direct.get("session_id"))
            chats |= {chat} if chat is not None else set()
        if named is not None:
            pinned.runs.add(named)
        elif card.task_id is not None and card.agent_id in oscar:
            # Without a task it is a used-up budget's: figures only.
            tasks = await oscar_task_members(db, [card.task_id])
            owners.add(tasks.get(card.task_id))

    owners |= set(
        await db.scalars(
            select(m.Responsibility.member_id).where(
                m.Responsibility.id.in_(pins.get("responsibility", ())),
                m.Responsibility.tenant_id == tenant,
            )
        )
    )
    pinned.runs |= {
        answered
        for answered in await db.scalars(
            select(m.ChatMessage.run_id).where(
                m.ChatMessage.session_id.in_(pins.get("chat_session", ())),
                m.ChatMessage.tenant_id == tenant,
                m.ChatMessage.run_id.is_not(None),
            )
        )
        if answered is not None
    }
    owners |= set((await oscar_run_members(db, pinned.runs)).values())
    owners |= set((await oscar_session_members(db, chats)).values())
    if run.agent_id not in oscar:
        pinned.entries |= {f"{OSCAR_SYSTEM}:member:{owner or _NOBODY}" for owner in owners}
    return pinned
