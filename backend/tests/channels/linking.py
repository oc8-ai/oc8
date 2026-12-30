"""Linking an account in a test that is about something else."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.channels import binding
from oc8.channels.content import content_mark


def sign_in(member: m.OrgMember) -> m.OrgMember:
    """As after a visit with a role that may talk to Oscar, which linking needs."""
    member.last_token_role = "operator"
    member.last_seen_at = dt.datetime.now(dt.UTC)
    return member


async def redeem_code(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, code: str, external_id: str
) -> m.ApprovalChannelBinding:
    """The real one, for somebody who may talk to Oscar at that moment. Afterwards they hold
    what the test gave them, and nothing more."""
    member = await db.scalar(
        select(m.OrgMember)
        .join(m.ApprovalChannelBinding, m.ApprovalChannelBinding.member_id == m.OrgMember.id)
        .where(m.ApprovalChannelBinding.code == code)
    )
    held = None
    if member is not None:
        held = (member.role_id, member.last_token_role, member.last_seen_at)
        member.role_id = None
        sign_in(member)
    link = await binding.redeem_code(
        db, tenant_id=tenant_id, channel=channel, code=code, external_id=external_id
    )
    if member is not None and held is not None:
        member.role_id, member.last_token_role, member.last_seen_at = held
        await db.flush()
    return link


async def mark_of(db: AsyncSession, approval_id: uuid.UUID) -> str:
    """What a button to approve the card, shown as it is now, hands back."""
    card = await db.get(m.ApprovalRequest, approval_id)
    return content_mark(card) if card is not None else ""
