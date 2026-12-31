"""Whose token it is: the member with its address, unless the sign-in it comes from is over.

A token names its member by the address (`Principal.subject`) and is good until it expires.
Meanwhile the member may be removed, and the address be free, or somebody else's. A removed
member's row stays, marked, and says when that was. Whoever gets another address leaves such a
row for the former one (`workspace.members.change_sign_in_address`), and a restore for every
address it takes from who had it (`backup.given_up`): see `ended_row`. A sign-in no later than
the newest of them is over: it does not open the organisation anew, nor another member's place
in it.

Asked for every request with a session (`api.deps.get_db`), and again wherever a member is
looked up or made by a token: they may be removed while their request runs.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.auth.principal import Principal
from oc8.auth.remember import session_predates_revocation
from oc8.db.base import uuid7
from oc8.models.identity import OrgMember

_FOUND: Final = "member_of_the_token"


class SignInEnded(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_401_UNAUTHORIZED,
            "signed out; sign in again",
            headers={"WWW-Authenticate": "Bearer"},
        )


def ended_row(
    tenant_id: uuid.UUID, subject: str, subject_uuid: uuid.UUID, at: dt.datetime
) -> dict[str, Any]:
    """An `org_member` row that says only that the sign-ins with this address ended `at`. It
    is a removed member's to everybody who reads members, with nothing of a person."""
    return {
        **{column.name: None for column in OrgMember.__table__.columns},
        "id": uuid7(),
        "tenant_id": tenant_id,
        "subject": subject,
        "subject_uuid": subject_uuid,
        "display_name": "",
        "all_departments": False,
        "onboarding_status": "completed",
        "created_at": at,
        "updated_at": at,
        "deleted_at": at,
    }


async def live_member(
    db: AsyncSession, tenant_id: uuid.UUID, subject: str, *, started_at: int | None = None
) -> OrgMember | None:
    """The member with this address who is in the organisation. Raises `SignInEnded` for a
    sign-in that `started_at` before the last one with the address was removed; None stands
    for no sign-in, or one that does not say. One statement."""
    # RLS already scopes this. Written out because the address is unique only within an
    # organisation: on an unbound session it would be looked up in all of them.
    here = (OrgMember.tenant_id == tenant_id, OrgMember.subject == subject)
    if started_at is None:
        live = select(OrgMember).where(*here, OrgMember.deleted_at.is_(None))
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
        db, principal.tenant_id, principal.subject, started_at=principal.started_at
    )


async def admit(db: AsyncSession, principal: Principal) -> None:
    """Refuse a request whose sign-in is over. Whom it found is kept for the first who asks
    (`admitted`), so that a gated route pays for one lookup."""
    if principal.kind == "operator" and principal.started_at is not None:
        db.info[_FOUND] = (principal, await member_of_token(db, principal))


async def admitted(db: AsyncSession, principal: Principal) -> OrgMember | None:
    """The member of this token: as `admit` just found them, or looked up."""
    found = db.info.pop(_FOUND, None)
    if found is not None and found[0] is principal:
        member: OrgMember | None = found[1]
        return member
    return await member_of_token(db, principal)
