"""When a member was last here (`OrgMember.last_seen_at`), and with which role.

Noted by whoever resolves the caller of a request (`scope._upsert_member`), and written as
its transaction commits: a run that the request moves on finds the visit there already. The
lock on the member is taken last, never waited for. A request that is refused undoes its own
transaction; `api.deps.get_db` then stores the visit in another.

Only sessions of `get_db` expect one. A run, a messenger or an external client's key
resolves people too, and none of them is a visit.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Executable, and_, case, event, or_, select, update
from sqlalchemy.orm import Session

from oc8.db.session import tenant_session
from oc8.models.identity import OrgMember

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: How far `last_seen_at` may lie behind: one write per member in this time.
NOTED_EVERY: Final = dt.timedelta(hours=24)
#: How far when they move a run on. The role it was started with counts for a day after its
#: sender was last here (`runtime.person.claimed_role`), and would end with them at the desk.
NOTED_WHEN_MOVING_A_RUN: Final = dt.timedelta(hours=1)

#: `Session.info` keys: a visit is expected here; the one there is; what was stored before it;
#: it is written, but not committed yet; and the request moves a run on.
_EXPECTED: Final = "member_visit_expected"
_VISIT: Final = "member_visit"
_BEFORE: Final = "member_visit_before"
_WRITTEN: Final = "member_visit_written"
_MOVES_A_RUN: Final = "member_visit_moves_a_run"


@dataclass(frozen=True)
class _Visit:
    tenant_id: uuid.UUID
    member_id: uuid.UUID
    role: str | None
    #: When the role was seen: one that came later is not overwritten.
    at: dt.datetime
    #: What was stored before it.
    seen_before: dt.datetime | None
    role_before: str | None


def expect_visit(db: AsyncSession) -> None:
    db.info[_EXPECTED] = True


def note_visit(db: AsyncSession, member: OrgMember, role: str | None) -> None:
    """`role`: the claim the visit is made with. To be called before it is taken over."""
    if not db.info.get(_EXPECTED):
        return
    # A request may resolve its caller again, and by then the role is taken over in this
    # transaction, which may still be undone: what the first time found is what is stored.
    transaction = db.sync_session.get_transaction()
    found_in, before = db.info.get(_BEFORE, (None, {}))
    if found_in is not transaction:
        before = {}
        db.info[_BEFORE] = (transaction, before)
    seen_before, role_before = before.setdefault(
        member.id, (member.last_seen_at, member.last_token_role)
    )
    db.info[_VISIT] = _Visit(
        tenant_id=member.tenant_id,
        member_id=member.id,
        role=role or None,
        at=dt.datetime.now(dt.UTC),
        seen_before=seen_before,
        role_before=role_before,
    )


def moves_a_run(db: AsyncSession) -> None:
    """The caller answers, decides or writes to a run. Without a visit it says nothing."""
    db.info[_MOVES_A_RUN] = True


def _due(info: dict[Any, Any]) -> tuple[_Visit, dt.timedelta] | None:
    visit: _Visit | None = info.get(_VISIT)
    if visit is None:
        return None
    every = NOTED_WHEN_MOVING_A_RUN if info.get(_MOVES_A_RUN) else NOTED_EVERY
    seen = visit.seen_before
    if visit.role == visit.role_before and seen is not None and seen > visit.at - every:
        return None
    return visit, every


def _visited(visit: _Visit, every: dt.timedelta) -> Executable:
    """Writes the date beside the role of the visit alone: beside another one it would keep
    that alive."""
    now = dt.datetime.now(dt.UTC)
    another_role = and_(
        OrgMember.last_token_role.is_distinct_from(visit.role),
        or_(OrgMember.last_token_role_at.is_(None), OrgMember.last_token_role_at < visit.at),
    )
    due = and_(
        OrgMember.last_token_role.is_not_distinct_from(visit.role),
        or_(OrgMember.last_seen_at.is_(None), OrgMember.last_seen_at <= now - every),
    )
    member = (
        select(OrgMember.id)
        .where(
            OrgMember.tenant_id == visit.tenant_id,
            OrgMember.id == visit.member_id,
            OrgMember.deleted_at.is_(None),
            or_(another_role, due),
        )
        # Whoever holds the row is changing it, or noting the same visit.
        .with_for_update(skip_locked=True, key_share=True)
    )
    return (
        update(OrgMember)
        .where(OrgMember.id == member.scalar_subquery())
        .values(
            last_seen_at=now,
            last_token_role=visit.role,
            last_token_role_at=case((another_role, visit.at), else_=OrgMember.last_token_role_at),
        )
        .execution_options(synchronize_session=False)
    )


# Before `audit.chain`'s: nobody who writes to the audit trail waits for it.
@event.listens_for(Session, "before_commit", insert=True)
def _on_before_commit(session: Session) -> None:
    # Also fires when a savepoint is released, which is not the commit.
    if session.in_nested_transaction() or (due := _due(session.info)) is None:
        return
    # The caller's own rows first: a fault of theirs is theirs to see.
    session.flush()
    try:
        connection = session.connection()
        with connection.begin_nested():
            session.info[_WRITTEN] = connection.execute(_visited(*due)).rowcount == 1
    except Exception:
        logger.warning("could not note a member's visit", exc_info=True)


@event.listens_for(Session, "after_commit")
def _on_after_commit(session: Session) -> None:
    if not session.in_nested_transaction() and session.info.pop(_WRITTEN, False):
        session.info.pop(_VISIT, None)


async def store_visit(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Write the visit `db` has not, now that its transaction is over. Never raises: a
    visit not written is one the next request writes."""
    due = _due(db.info)
    db.info.pop(_VISIT, None)
    if due is None:
        return
    try:
        async with tenant_session(tenant_id) as own:
            await own.execute(_visited(*due))
    except Exception:
        logger.warning("could not note a member's visit", exc_info=True)
