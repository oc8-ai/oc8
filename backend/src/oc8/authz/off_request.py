"""What a member may do with nobody signed in: from a messenger, or for a message of
theirs that a run did not read in time.

Deciding, delegating and changing need something stored: an assigned role, a seat or
`all_departments`. A role known only from sign-in may have been taken away at the identity
provider since, so it lets its member chat and read, and only for `SIGN_IN_ROLE_MAX_AGE`
after they were last here (`authz.last_seen`).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import APPROVAL_DECIDE, COPILOT_USE
from oc8.authz.scope import DepartmentScope, scope_for_member

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.models.identity import OrgMember
    from oc8.runtime.person import KeptRole

SIGN_IN_ROLE_MAX_AGE: Final = dt.timedelta(days=30)


@dataclass(frozen=True)
class OffRequestRights:
    #: May talk to Oscar (`copilot:use`).
    may_chat: bool
    #: The role from sign-in, while it counts and no role is assigned. Only ever for
    #: reading: whatever decides, delegates or changes asks `scope`.
    read_role: str | None
    #: Where they stand by what is stored, never by sign-in.
    scope: DepartmentScope

    @property
    def may_decide_own(self) -> bool:
        """Whether they answer a card that is theirs alone: whoever may chat, and whoever
        a stored right lets decide somewhere."""
        return self.may_chat or self.scope.holds_anywhere(APPROVAL_DECIDE)


async def off_request_rights(db: AsyncSession, member: OrgMember) -> OffRequestRights:
    scope = await scope_for_member(db, member)
    if member.deleted_at is not None:
        return OffRequestRights(may_chat=False, read_role=None, scope=scope)
    read_role = _recent_sign_in_role(member) if member.role_id is None else None
    authority = await authority_for_member(db, member, token_role=read_role)
    return OffRequestRights(
        may_chat=COPILOT_USE in authority.tenant_wide, read_role=read_role, scope=scope
    )


async def role_to_read_with(
    db: AsyncSession, run: Any, member: OrgMember, kept: KeptRole = "operator_role"
) -> str | None:
    """The role beyond what is stored that `member` READS with in the chat turn `run`: the
    one they signed in with for a web turn (`runtime.person.claimed_role`), and for one from
    a messenger what `off_request_rights` finds now, whenever the turn was written. None for
    any other run, and for a turn they did not write."""
    from oc8.copilot.door import chat_door
    from oc8.runtime.person import claimed_role, person_context, wrote_the_turn

    if (role := await claimed_role(db, run, member.id, kept)) is not None:
        return role
    context = person_context(run)
    if chat_door(run.source, context) != "messenger" or not wrote_the_turn(context, member.id):
        return None
    return (await off_request_rights(db, member)).read_role


def _recent_sign_in_role(member: OrgMember) -> str | None:
    seen = member.last_seen_at
    if seen is None or dt.datetime.now(dt.UTC) - seen > SIGN_IN_ROLE_MAX_AGE:
        return None
    return member.last_token_role
