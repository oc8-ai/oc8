"""Whose token it is: the member with its address, unless the sign-in it comes from is over.

A token is good until it expires. Meanwhile its member may be removed, or get another address,
and the address be free, or somebody else's. A token of oc8's own names the member by id
(`Principal.member_id`): only that one, there and under that address, is whom it is for.

Any other token, of an outside directory or a development login, has the address alone
(`Principal.subject`). A removed member's row stays, marked, and says when that was: a sign-in
no later than the newest removal of the address is over. A later one is somebody's who was
added again, or is new here.

Asked for every request with a session (`api.deps.get_db`), and again wherever a member is
looked up or made by a token: they may be removed while their request runs.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.auth.principal import Principal
from oc8.auth.remember import session_predates_revocation
from oc8.models.identity import OrgMember

_FOUND: Final = "member_of_the_token"


class SignInEnded(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_401_UNAUTHORIZED,
            "signed out; sign in again",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def live_member(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    subject: str,
    *,
    started_at: int | None = None,
    member_id: uuid.UUID | None = None,
) -> OrgMember | None:
    """The member with this address who is in the organisation. Raises `SignInEnded` for a
    sign-in that `started_at` before the last one with the address was removed (None: no
    sign-in, or one that does not say), and for one of `member_id` who is not that member.
    One statement."""
    # RLS already scopes this. Written out because the address is unique only within an
    # organisation: on an unbound session it would be looked up in all of them.
    here = (OrgMember.tenant_id == tenant_id, OrgMember.subject == subject)
    live = select(OrgMember).where(*here, OrgMember.deleted_at.is_(None))
    if member_id is not None:
        whose = (await db.scalars(live.where(OrgMember.id == member_id))).first()
        if whose is None:
            raise SignInEnded
        return whose
    if started_at is None:
        return (await db.scalars(live)).first()
    # The one who is there, if any, and the newest who is not. The column besides the row:
    # a member this session read before says what they were then.
    rows = await db.execute(
        select(OrgMember, OrgMember.deleted_at)
        .where(*here)
        .order_by(OrgMember.deleted_at.desc().nulls_first())
        .limit(2)
    )
    member: OrgMember | None = None
    for row, removed_at in rows:
        if removed_at is None:
            member = row
        elif session_predates_revocation(removed_at, started_at):
            raise SignInEnded
        else:
            break
    return member


async def member_of_token(db: AsyncSession, principal: Principal) -> OrgMember | None:
    return await live_member(
        db,
        principal.tenant_id,
        principal.subject,
        started_at=principal.started_at,
        member_id=principal.member_id,
    )


async def admit(db: AsyncSession, principal: Principal) -> None:
    """Refuse a request whose sign-in is over. Whom it found is kept for the first who asks
    (`admitted`), so that a gated route pays for one lookup."""
    if principal.kind == "operator" and (principal.started_at or principal.member_id):
        db.info[_FOUND] = (principal, await member_of_token(db, principal))


async def admitted(db: AsyncSession, principal: Principal) -> OrgMember | None:
    """The member of this token: as `admit` just found them, or looked up."""
    found = db.info.pop(_FOUND, None)
    if found is not None and found[0] is principal:
        member: OrgMember | None = found[1]
        return member
    return await member_of_token(db, principal)
