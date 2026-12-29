"""When a member was last here (`OrgMember.last_seen_at`).

Noted by whoever resolves the caller of a request (`scope._upsert_member`), written by
`api.deps.get_db` once the request is over: in a transaction of its own, so the request
holds no lock on the member and its own stays a reading one. A run, a messenger or an
external client's key resolves people too, but never through `get_db`, so none of them
counts as a visit.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import and_, or_, select, update

from oc8.db.session import tenant_session
from oc8.models.identity import OrgMember

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: How far `last_seen_at` may lie behind: one write per member in this time.
NOTED_EVERY: Final = dt.timedelta(hours=24)

#: `db.info` key: the member of this request, not noted for `NOTED_EVERY`.
_VISITOR: Final = "member_visiting"


def note_visit(db: AsyncSession, member: OrgMember, role: str | None) -> None:
    """Have the visit written after the request, unless one was a short time ago. `role`:
    the claim it was made with. One that is gone is forgotten at once."""
    seen = member.last_seen_at
    role = role or None
    if (
        seen is None
        or seen <= dt.datetime.now(dt.UTC) - NOTED_EVERY
        or (role is None and member.last_token_role is not None)
    ):
        db.info[_VISITOR] = (member.id, role)


async def store_visit(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Write what `note_visit` left on `db`, whose transaction is over. Never raises: a
    visit not written is one the next request writes."""
    visitor = db.info.pop(_VISITOR, None)
    if visitor is None:
        return
    member_id, role = visitor
    now = dt.datetime.now(dt.UTC)
    due = or_(OrgMember.last_seen_at.is_(None), OrgMember.last_seen_at <= now - NOTED_EVERY)
    values: dict[str, Any] = {"last_seen_at": now}
    if role is None:
        due = or_(due, OrgMember.last_token_role.is_not(None))
        values |= {"last_token_role": None, "last_token_role_at": now}
    else:
        # A date beside another role than this visit's would keep that one alive.
        due = and_(due, OrgMember.last_token_role == role)
    visited = (
        select(OrgMember.id)
        .where(
            OrgMember.tenant_id == tenant_id,
            OrgMember.id == member_id,
            OrgMember.deleted_at.is_(None),
            due,
        )
        # Whoever holds the row is changing it, or noting the same visit.
        .with_for_update(skip_locked=True, key_share=True)
    )
    try:
        async with tenant_session(tenant_id) as own:
            await own.execute(
                update(OrgMember)
                .where(OrgMember.id == visited.scalar_subquery())
                .values(**values)
                .execution_options(synchronize_session=False)
            )
    except Exception:
        logger.warning("could not note a member's visit", exc_info=True)
