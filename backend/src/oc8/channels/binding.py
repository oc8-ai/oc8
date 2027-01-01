"""Linking a messenger account to an oc8 user, and unlinking it again (§5.6).

This is the part of an approval channel that decides whether it is safe at all.
A Telegram chat id is not a user; a WhatsApp phone number is a value anyone can
put in a message. If oc8 inferred the link from either, the bot's name plus a
spoofed number would be enough to approve a refund.

So the link is never inferred. An authenticated person asks oc8 for a code, sends
that code to the bot, and the bot exchanges it. Three properties make that hold:

* the code is single-use and short-lived, so a screenshot in a chat history is
  not a standing credential;
* it is compared in constant time, because it is a bearer token for the moments
  it is alive;
* an unknown sender is answered with nothing that tells them whether an account
  exists -- an error that distinguishes "no such code" from "code already used"
  is a probe oracle.
"""

from __future__ import annotations

import datetime as dt
import hmac
import logging
import secrets
import uuid
from collections.abc import Callable, Collection

from sqlalchemy import ColumnElement, Select, and_, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.repo import card_department, is_personal_card
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.authority import assigned_role_holds
from oc8.authz.off_request import off_request_rights
from oc8.authz.permissions import APPROVAL_DECIDE_ANY, APPROVAL_VIEW_ANY, SEAT_PERMISSIONS
from oc8.authz.scope import APPROVAL_VIEW
from oc8.models.identity import OrgMember, OrgMemberDepartment

logger = logging.getLogger(__name__)

#: The seat roles that carry `approval:view`, i.e. the ones a fan-out may reach.
#: Derived from the vocabulary rather than spelled as `!= 'dept_viewer'` so the
#: seat table and the notification cannot drift apart.
_SEATS_THAT_MAY_BE_TOLD: frozenset[str] = frozenset(
    role for role, carried in SEAT_PERMISSIONS.items() if APPROVAL_VIEW in carried
)

#: Long enough that guessing is hopeless, short enough to type from a phone.
#: 32 bits of entropy would be guessable at a few requests a second; this is 60.
CODE_BYTES = 8

#: A code is quoted into a chat by hand. Ten minutes is long enough for someone
#: to switch apps and paste it, short enough that a code left in a chat history
#: is worthless by the time anybody scrolls back to it.
CODE_TTL = dt.timedelta(minutes=10)


_NOT_VALID = "that code is not valid"


class BindingError(Exception):
    """A code could not be redeemed. Deliberately one type with one message:
    telling "expired" from "already used" from "never existed" would let anyone
    with the bot's address probe for live codes."""


def _now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


def is_live() -> ColumnElement[bool]:
    """Whether a row is a link: made, and not ended. Everything that asks takes it from here."""
    return and_(
        m.ApprovalChannelBinding.external_id.is_not(None),
        m.ApprovalChannelBinding.revoked_at.is_(None),
    )


def _links_of_members(tenant_id: uuid.UUID) -> Select[tuple[m.ApprovalChannelBinding]]:
    """The live links of the members who are still here."""
    return (
        select(m.ApprovalChannelBinding)
        .join(OrgMember, OrgMember.id == m.ApprovalChannelBinding.member_id)
        .where(
            m.ApprovalChannelBinding.tenant_id == tenant_id,
            is_live(),
            OrgMember.tenant_id == tenant_id,
            OrgMember.deleted_at.is_(None),
        )
    )


#: Of several links: the one last used, and of those never used the one linked last.
_LAST_USED_FIRST = (
    m.ApprovalChannelBinding.last_used_at.desc().nulls_last(),
    m.ApprovalChannelBinding.updated_at.desc(),
    m.ApprovalChannelBinding.id,
)


def new_code() -> str:
    return secrets.token_urlsafe(CODE_BYTES)


async def issue_code(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    channel: str,
    member_id: uuid.UUID | None = None,
) -> m.ApprovalChannelBinding:
    """Start a binding for an authenticated user. Returns the row; the CALLER
    shows `code` to that user and nobody else.

    `member_id` is the person this phone speaks for, and it is written HERE --
    at the one authenticated moment in the whole channel flow -- because the
    webhook that redeems the code carries no token and could only guess. A
    binding issued without one decides nothing and is told nothing: that is the
    state every pre-slice-1 row is in, deliberately un-grandfathered, and it is
    the safe default for any caller that has not been taught to resolve a member.

    Raises `BindingError`, and writes nothing, for a member who was removed meanwhile.
    """
    if member_id is not None and not await _still_here(db, member_id):
        raise BindingError("you are no longer a member of this organisation")
    row = m.ApprovalChannelBinding(
        tenant_id=tenant_id,
        channel=channel,
        user_id=user_id,
        member_id=member_id,
        external_id=None,
        code=new_code(),
        code_expires_at=_now() + CODE_TTL,
    )
    db.add(row)
    await db.flush()
    # One open code per person and channel: the newest. Ended after the new one is written,
    # so that the member's row is held before the codes', as when a member is removed.
    await db.execute(
        update(m.ApprovalChannelBinding)
        .where(
            _same_person_and_channel(row),
            _is_open_code(),
            m.ApprovalChannelBinding.id != row.id,
        )
        .values(revoked_at=_now())
    )
    return row


def _is_open_code() -> ColumnElement[bool]:
    """Neither a link yet nor ended. It may have expired."""
    return and_(
        m.ApprovalChannelBinding.external_id.is_(None),
        m.ApprovalChannelBinding.revoked_at.is_(None),
    )


async def _find_code(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, code: str
) -> m.ApprovalChannelBinding | None:
    """The row of a code that may still be redeemed.

    Compared in constant time against every such code rather than looked up by equality: a
    code is a bearer token while it lives, and an indexed lookup leaks its prefix through
    timing. The set is small: one per person who asked within `CODE_TTL`.
    """
    rows = await db.scalars(
        select(m.ApprovalChannelBinding)
        .where(
            m.ApprovalChannelBinding.tenant_id == tenant_id,
            m.ApprovalChannelBinding.channel == channel,
            _is_open_code(),
            m.ApprovalChannelBinding.code_expires_at > _now(),
        )
        .execution_options(populate_existing=True)
    )
    match = None
    for row in rows:
        if row.code is not None and hmac.compare_digest(row.code.encode(), code.encode()):
            match = row
    return match


async def redeem_code(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, code: str, external_id: str
) -> m.ApprovalChannelBinding:
    """Turn a code somebody sent the bot into a live binding.

    The new link wins: whoever wrote from the account holds it now. A link a
    colleague had on it ends here, in the same transaction, and they are told in
    oc8. In another organisation the account may be linked too.

    Raises `BindingError` for every failure, with one message.
    """
    # Every single word somebody writes to the bot comes here. One that is no code waits for
    # nobody.
    if await _find_code(db, tenant_id=tenant_id, channel=channel, code=code) is None:
        raise BindingError(_NOT_VALID)
    # One at a time per channel. Two codes sent at once -- for one account, or of
    # one person -- would each not see the link the other is making.
    key = f"channel-link:{tenant_id}:{channel}"
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    match = await _find_code(db, tenant_id=tenant_id, channel=channel, code=code)
    if match is None or not await _still_open(db, match) or not await _may_link(db, match):
        raise BindingError(_NOT_VALID)

    # Somebody re-binding replaces their own earlier account rather than
    # accumulating two: an approver who switches phones should not leave a live
    # binding on the old one, and nobody thinks to revoke it.
    previous = await _live_for_person(db, match)
    held = await resolve(db, tenant_id=tenant_id, channel=channel, external_id=external_id)
    member = await db.get(m.OrgMember, match.member_id) if match.member_id is not None else None
    for old in previous:
        await _end(db, old, by=member, reason="the same person linked an account again")
    if held is not None and held.revoked_at is None:
        await _end(
            db,
            held,
            by=member,
            action="channel.link_taken_over",
            reason="somebody else linked the account",
        )
        await _tell_former_holder(db, held)
    # Before the new link is written: the account is unique among the live ones.
    await db.flush()

    match.external_id = external_id
    match.code = None
    match.code_expires_at = None
    # They have just written from it.
    match.last_used_at = _now()
    await _audit(db, match, action="channel.linked", by=member)
    await db.flush()
    return match


async def _may_link(db: AsyncSession, row: m.ApprovalChannelBinding) -> bool:
    """Whether the person of this code may still talk to Oscar, as when they asked for it.
    One made without a member speaks for nobody and is not asked."""
    if row.member_id is None:
        return True
    member = await member_now(db, row.member_id)
    return member is not None and (await off_request_rights(db, member)).may_chat


async def _still_here(db: AsyncSession, member_id: uuid.UUID) -> bool:
    """Whether the member is in the organisation, and stays so until this transaction ends."""
    here = await db.scalar(
        select(OrgMember.id)
        .where(OrgMember.id == member_id, OrgMember.deleted_at.is_(None))
        .with_for_update(read=True)
    )
    return here is not None


async def _still_open(db: AsyncSession, row: m.ApprovalChannelBinding) -> bool:
    """Whether the code still stands and its member is still here, both held
    until this transaction ends: removing a member ends their codes too, and
    may happen right now. The member first, as the removal takes them."""
    if row.member_id is not None and not await _still_here(db, row.member_id):
        return False
    still = await db.scalar(
        select(m.ApprovalChannelBinding.id)
        .where(
            m.ApprovalChannelBinding.id == row.id,
            m.ApprovalChannelBinding.revoked_at.is_(None),
        )
        .with_for_update()
    )
    return still is not None


async def _end(
    db: AsyncSession,
    row: m.ApprovalChannelBinding,
    *,
    by: m.OrgMember | None,
    action: str = "channel.link_ended",
    reason: str,
    principal: Principal | None = None,
) -> None:
    row.revoked_at = _now()
    # A code nobody redeemed was no link yet.
    if row.external_id is not None:
        await _audit(db, row, action=action, by=by, reason=reason, principal=principal)


async def _audit(
    db: AsyncSession,
    row: m.ApprovalChannelBinding,
    *,
    action: str,
    by: m.OrgMember | None,
    reason: str | None = None,
    principal: Principal | None = None,
) -> None:
    """Whose link it is and on which channel, never the account: that is theirs
    (`BindingDTO.bound`). `by`: the member who did it."""
    await append_event(
        db,
        tenant_id=row.tenant_id,
        actor_type="operator" if by is not None or principal is not None else "system",
        actor_id=by.id if by is not None else None,
        category="channel",
        action=action,
        resource={
            "binding_id": str(row.id),
            "channel": row.channel,
            "member_id": str(row.member_id) if row.member_id is not None else None,
        },
        reason=reason,
        principal=principal,
        originating_operator=by.subject if by is not None else None,
    )


async def _tell_former_holder(db: AsyncSession, row: m.ApprovalChannelBinding) -> None:
    from oc8.notifications.events import on_link_taken_over

    holder = await db.get(m.OrgMember, row.member_id) if row.member_id is not None else None
    if holder is not None and holder.deleted_at is None:
        await on_link_taken_over(db, row)


async def end_links_of(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
    """End every link of a member who leaves, and every code they have not used."""
    rows = await db.scalars(
        select(m.ApprovalChannelBinding)
        .where(
            m.ApprovalChannelBinding.tenant_id == tenant_id,
            m.ApprovalChannelBinding.member_id == member_id,
            m.ApprovalChannelBinding.revoked_at.is_(None),
        )
        .order_by(m.ApprovalChannelBinding.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in rows.all():
        await _end(db, row, by=None, reason="the member was removed")
    await db.flush()


def _same_person_and_channel(link: m.ApprovalChannelBinding) -> ColumnElement[bool]:
    same = [m.ApprovalChannelBinding.user_id == link.user_id]
    if link.member_id is not None:
        same.append(m.ApprovalChannelBinding.member_id == link.member_id)
    return and_(
        m.ApprovalChannelBinding.tenant_id == link.tenant_id,
        m.ApprovalChannelBinding.channel == link.channel,
        or_(*same),
    )


async def _live_for_person(
    db: AsyncSession, link: m.ApprovalChannelBinding
) -> list[m.ApprovalChannelBinding]:
    """The live links, on its channel, of the person `link` is for."""
    rows = await db.scalars(
        select(m.ApprovalChannelBinding).where(_same_person_and_channel(link), is_live())
    )
    return list(rows)


async def resolve(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, external_id: str
) -> m.ApprovalChannelBinding | None:
    """The binding an inbound message belongs to, or None.

    None means "this sender may not decide anything here". The caller must say
    nothing more than that -- see `BindingError`.
    """
    return (
        await db.execute(
            select(m.ApprovalChannelBinding).where(
                m.ApprovalChannelBinding.tenant_id == tenant_id,
                m.ApprovalChannelBinding.channel == channel,
                m.ApprovalChannelBinding.external_id == external_id,
                is_live(),
            )
        )
    ).scalar_one_or_none()


async def has_ever_been_bound(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, external_id: str
) -> bool:
    """Whether this messenger account has ANY binding row here at all --
    revoked ones and member-less ones included.

    Deliberately wider than `resolve`, and used for exactly one thing: deciding
    whether the bot may open its mouth at all. An account that has been through
    the link-code flow at least once already has a relationship with this
    tenant, so a refusal aimed at it discloses nothing it could not already
    infer. An account with NO row whatsoever is a stranger who merely found the
    bot's address, and answering one of those turns the bot into an
    unauthenticated outbound-message amplifier.

    It is NOT an authorization check and must never be used as one: every
    caller that acts on a message still goes through `resolve` (live, unrevoked,
    with a member behind it) first, and every refusal is still the same
    sentence.
    """
    count = await db.scalar(
        select(func.count())
        .select_from(m.ApprovalChannelBinding)
        .where(
            m.ApprovalChannelBinding.tenant_id == tenant_id,
            m.ApprovalChannelBinding.channel == channel,
            m.ApprovalChannelBinding.external_id == external_id,
        )
    )
    return bool(count)


async def member_now(db: AsyncSession, member_id: uuid.UUID) -> OrgMember | None:
    """The member as stored now: the run that raises a card may have read them long ago."""
    # What this session has changed itself would be overwritten.
    await db.flush()
    return await db.get(OrgMember, member_id, populate_existing=True)


async def recipients(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    department_id: uuid.UUID | None,
    action_type: str,
    only_member: uuid.UUID | None,
    to_answer: bool = True,
) -> list[m.ApprovalChannelBinding]:
    """Everyone bound to this channel who may be told about THIS department's
    approval. Which one of their links a new card goes to is not decided here but by
    `chosen_links`: a card is closed wherever it was sent.

    `department_id` is a required keyword rather than an optional filter, and
    that is the same forcing trick `decide_approval`'s `actor` uses: a caller
    added next year cannot fan out to a whole tenant by omission. Until this
    slice the query filtered on tenant and channel alone, so a Head of Sales who
    had bound Telegram was messaged about Engineering's held tool calls -- with
    the title and the amount in the notification, which is a disclosure before
    anybody has decided anything.

    `department_id is None` means the approval is TENANT-WIDE (the budget
    incident), and reaches only the unrestricted. It must not be read as "no
    department filter": that is the same fail-open shape as skipping an empty
    `IN ()`.

    A binding is kept only when the person behind it is still present and either
    stands in every department (`all_departments`, or an assigned role that sees or
    decides everywhere) or holds a live seat in this one. A role known only from
    sign-in counts for nothing here, as in `scope_for_binding`. Three things
    earn their place: the INNER join (a binding whose `member_id` is NULL names
    nobody -- that is every row from before this slice, deliberately not
    grandfathered -- and an inner join drops it without a second predicate),
    `deleted_at IS NULL` (nothing writes it yet -- offboarding is §10 item 9 --
    but the predicate is what makes that a one-line change rather than an audit
    of every fan-out), and `revoked_at IS NULL` on the seat (a revoked approver
    stops being told on the next approval rather than on the next token).

    The orphan count below is the SIGNAL for that first one. Dropping every
    pre-slice binding is deliberate, and it is also silent: on the live system it
    is the demo's Telegram binding, which simply stops receiving announcements and
    withdrawals with nothing logged and `raise_approval` succeeding. The only
    trace was a comment in migration 0046. One small indexed count per announce
    buys a line that names the row and the fix.

    A personal department's card (`approvals.repo.is_personal_card`, so every
    `action_type` but `ADMIN_KEPT_ACTIONS`, ruling R2) reaches its owner and
    nobody else -- not `all_departments` (spec A4). `action_type` is required
    for the same forcing reason as `department_id`.

    `only_member` names the ONE person a member-owned card goes to
    (`approvals.repo.is_member_web_card`): that member's live binding on this
    channel and nobody else's, the department ignored. Required, with no
    default, for the same forcing reason: None states "the department decides
    who is told", and no caller reaches the narrow audience -- or leaves it --
    by forgetting an argument. A member with no live binding here, or who has left,
    is told nothing. Nor is one who could not answer it from here
    (`OffRequestRights.may_decide_own`) asked to; `to_answer=False` is for closing a card,
    which they may have been sent while they could.
    """
    seat = (
        select(OrgMemberDepartment.id)
        .where(
            OrgMemberDepartment.member_id == OrgMember.id,
            OrgMemberDepartment.department_id == department_id,
            OrgMemberDepartment.revoked_at.is_(None),
            # Both seat roles carry `approval:view` today, so this is inert --
            # and it is written from `SEAT_PERMISSIONS` rather than assumed, so a
            # third seat role added tomorrow does not start receiving other
            # people's approvals by inheriting the shape of this query.
            OrgMemberDepartment.seat_role.in_(_SEATS_THAT_MAY_BE_TOLD),
        )
        .exists()
    )
    kind, owner_member_id = await card_department(db, department_id)
    everywhere = or_(
        OrgMember.all_departments, assigned_role_holds(APPROVAL_VIEW_ANY, APPROVAL_DECIDE_ANY)
    )
    covers: ColumnElement[bool]
    if only_member is not None:
        covers = OrgMember.id == only_member
        if to_answer:
            owner = await member_now(db, only_member)
            if owner is None or not (await off_request_rights(db, owner)).may_decide_own:
                covers = false()
    elif is_personal_card(action_type, department_kind=kind):
        # The owner's own seat, nothing else; a department with no owner
        # reaches nobody (fail closed). A departed owner is dropped by
        # `deleted_at IS NULL` below.
        covers = (
            and_(OrgMember.id == owner_member_id, seat) if owner_member_id is not None else false()
        )
    elif department_id is None:
        covers = everywhere
    else:
        covers = or_(everywhere, seat)

    orphans = (
        await db.scalar(
            select(func.count())
            .select_from(m.ApprovalChannelBinding)
            .where(
                m.ApprovalChannelBinding.tenant_id == tenant_id,
                m.ApprovalChannelBinding.channel == channel,
                is_live(),
                m.ApprovalChannelBinding.member_id.is_(None),
            )
        )
    ) or 0
    if orphans:
        logger.warning(
            "%d live %s binding(s) in tenant %s name no org_member and are being "
            "skipped: they predate migration 0046 and were deliberately not "
            "grandfathered (inventing a member per binding would collide with "
            "uq_org_member_subject_uuid the first time that human signs in). "
            "Re-issue them with POST /channels/%s/link.",
            orphans,
            channel,
            tenant_id,
            channel,
        )

    return list(
        (
            await db.execute(
                _links_of_members(tenant_id).where(
                    m.ApprovalChannelBinding.channel == channel, covers
                )
            )
        )
        .scalars()
        .all()
    )


async def revoke(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    by: m.OrgMember | None = None,
    principal: Principal | None = None,
) -> m.ApprovalChannelBinding | None:
    """Take an account's right to decide away. Kept as a row with `revoked_at`
    rather than deleted: which account could approve, and until when, is exactly
    the sort of question an audit asks afterwards."""
    row = await db.get(
        m.ApprovalChannelBinding, binding_id, populate_existing=True, with_for_update=True
    )
    if row is None or row.tenant_id != tenant_id:
        return None
    if row.revoked_at is None:
        await _end(db, row, by=by, reason="the link was removed in oc8", principal=principal)
        await db.flush()
    return row


async def end_own(
    db: AsyncSession, *, member: m.OrgMember, binding_id: uuid.UUID, principal: Principal
) -> bool:
    """End a link of the member's own. False for whatever else the id may be -- a
    colleague's, one that has ended, an unused code, nothing at all: which, nobody is told."""
    row = await db.scalar(
        select(m.ApprovalChannelBinding)
        .where(
            m.ApprovalChannelBinding.id == binding_id,
            m.ApprovalChannelBinding.tenant_id == member.tenant_id,
            m.ApprovalChannelBinding.member_id == member.id,
            is_live(),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return False
    await _end(db, row, by=member, reason="its member removed the link", principal=principal)
    await db.flush()
    return True


async def own_links(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[m.ApprovalChannelBinding]:
    """The member's live links, the last used first."""
    rows = await db.scalars(
        _links_of_members(tenant_id)
        .where(m.ApprovalChannelBinding.member_id == member_id)
        .order_by(*_LAST_USED_FIRST)
    )
    return list(rows)


async def chosen_links(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_ids: Collection[uuid.UUID],
    reaches: Callable[[m.ApprovalChannelBinding], bool] | None,
) -> dict[uuid.UUID, m.ApprovalChannelBinding]:
    """`channel_for`, for several members in one statement. `reaches`: whether anything can
    be sent to a link at all (`dispatch.reaches`); one that nothing can be sent to is passed
    over like one that has ended. None asks for the link whatever its channel can do, and has
    to be said: forgotten, it names a place where nothing arrives."""
    rows = await db.scalars(
        _links_of_members(tenant_id)
        .outerjoin(
            m.CopilotProfile,
            and_(
                m.CopilotProfile.tenant_id == tenant_id,
                m.CopilotProfile.member_id == m.ApprovalChannelBinding.member_id,
                m.CopilotProfile.channel == m.ApprovalChannelBinding.channel,
            ),
        )
        .where(m.ApprovalChannelBinding.member_id.in_(member_ids))
        .order_by(m.CopilotProfile.id.is_(None), *_LAST_USED_FIRST)
    )
    chosen: dict[uuid.UUID, m.ApprovalChannelBinding] = {}
    for row in rows:
        assert row.member_id is not None
        if row.member_id not in chosen and (reaches is None or reaches(row)):
            chosen[row.member_id] = row
    return chosen


async def channel_for(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    reaches: Callable[[m.ApprovalChannelBinding], bool] | None,
) -> m.ApprovalChannelBinding | None:
    """The one link a member's notices and approvals go to: on the messenger they chose, if
    they have a live link there, else the one last used. A reply does not ask this: it goes
    where the message came from (`account_of`)."""
    links = await chosen_links(db, tenant_id=tenant_id, member_ids=[member_id], reaches=reaches)
    return links.get(member_id)


async def note_use(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, external_id: str, at: dt.datetime
) -> None:
    """That a message or tap from this account was accepted at `at`. Waits for nobody: while
    somebody else holds the row, nothing is noted. An account linked anew since then keeps
    its own time."""
    free = (
        select(m.ApprovalChannelBinding.id)
        .where(
            m.ApprovalChannelBinding.tenant_id == tenant_id,
            m.ApprovalChannelBinding.channel == channel,
            m.ApprovalChannelBinding.external_id == external_id,
            is_live(),
            or_(
                m.ApprovalChannelBinding.last_used_at.is_(None),
                m.ApprovalChannelBinding.last_used_at < at,
            ),
        )
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        update(m.ApprovalChannelBinding)
        .where(m.ApprovalChannelBinding.id.in_(free))
        # `updated_at` goes on saying when it was linked.
        .values(last_used_at=at, updated_at=m.ApprovalChannelBinding.updated_at)
        .execution_options(synchronize_session=False)
    )


async def account_of(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, channel: str
) -> str | None:
    """The account a member has linked on a channel now, None if they have none
    or are no longer here. What is for a member goes there, asked for when it is
    sent: an account stored earlier may be somebody else's by then."""
    link = await db.scalar(
        _links_of_members(tenant_id)
        .where(
            m.ApprovalChannelBinding.channel == channel,
            m.ApprovalChannelBinding.member_id == member_id,
        )
        # One made before two codes at once were ordered may stand beside another.
        .order_by(*_LAST_USED_FIRST)
        .limit(1)
    )
    return link.external_id if link is not None else None
