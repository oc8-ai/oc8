"""The only legal way to load or list an approval for a HUMAN (§0.B, §4).

Not a convenience layer. `api/v1/feed.py` has listed approvals filtered on status
alone since the day it was written, and that is not because anybody decided the
whole company should see them -- it is because nothing forced a new list to say
whose they are. So the term lives here, `decide_approval` asks it again, and
`tests/approvals/test_reads_go_through_the_scoped_repository.py` fails the build
for a `select(m.ApprovalRequest)` written anywhere else.

The one shape this module exists to make unwritable:

    if scope.viewable:
        stmt = stmt.where(ApprovalRequest.department_id.in_(scope.viewable))

`WHERE department_id IN ()` is not valid SQL, so skipping the filter when the set
is empty is the natural way to write it -- and it fails OPEN, handing a seatless
employee every approval in the tenant. An empty scope gets a constant-false
department term here, never an `IN` -- it sees its own member-owned cards
(`is_member_owned`) and nothing else.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    and_,
    bindparam,
    cast,
    extract,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import aliased

from oc8.db.lists import one_of
from oc8.departments.repo import is_private_to, private_department_ids
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, Department
from oc8.models.identity import OrgMember
from oc8.models.ops import ApprovalRequest

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.authz.scope import DecisionActor, DepartmentScope

#: A list endpoint with no ceiling is a denial of service with a friendly name;
#: §5 fixes the default at 100 and the ceiling at 500.
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: The approval an offer of direct access raises (copilot direct access §3).
DIRECT_ACCESS_ACTION = "direct_access"

#: The cards a personal department files that stay with the admins (ruling
#: R2): what they say is metadata -- a budget incident's spend, a blast-radius
#: alarm's title, record count, entity and record reference (ruling U3). They
#: are seen, decided and announced like a standard department's card. Every
#: other card a personal agent raises is its owner's alone (spec A4).
ADMIN_KEPT_ACTIONS: frozenset[str] = frozenset({"budget_incident", "blast_radius"})

#: The admin-kept cards a personal department's OWNER may decide too, in their
#: own department (ruling U3): stopping or letting their own agent's run go on
#: is theirs to say, while lifting a budget stays `budget:manage`. Read by
#: `approvals.service._may_apply_the_effect` and by `raise_approval`, which
#: tells the owner of one.
OWNER_DECIDES_TOO: frozenset[str] = frozenset({"blast_radius"})


def is_member_owned(approval: ApprovalRequest) -> bool:
    """A card only one person answers: a direct-access offer, or the person's
    stage of a direct write (copilot direct access §3; a department's own
    policy adds a second card after it, `department_after_person`). Its title and purpose are
    that person's, so it is nobody else's to see either -- whatever
    `department_id` it carries."""
    info = (approval.payload or {}).get("direct_access")
    return approval.action_type == DIRECT_ACCESS_ACTION or (
        isinstance(info, dict) and info.get("decider") == "member"
    )


def direct_access_owner(approval: ApprovalRequest) -> uuid.UUID | None:
    """The member who alone decides this approval: the conversation's member
    for a direct-access offer, and for the person's stage of a direct write.
    None for every other approval -- and for an owned one whose member cannot
    be read, which therefore nobody decides (`is_member_owned` still holds)."""
    if not is_member_owned(approval):
        return None
    info = (approval.payload or {}).get("direct_access")
    if not isinstance(info, dict):
        return None
    try:
        return uuid.UUID(str(info.get("member_id")))
    except ValueError:
        return None


def goes_to_its_persons_phone(approval: ApprovalRequest) -> bool:
    """A member-owned card that may reach that member's own messenger. Not an offer to use an
    organisation's login in a conversation: what it opens never counts for words from a
    messenger, so a yes from there would open nothing."""
    return is_member_owned(approval) and approval.action_type != DIRECT_ACCESS_ACTION


def is_member_web_card(approval: ApprovalRequest) -> bool:
    """A member-owned card that asks for a web host or a web search on the
    person's own chat turn (`connections.direct_access.web_hold`, which sets
    `direct_access.web_scope`). On the person's own messenger it shows the
    whole address or the search words (`channels.content.card_content`)."""
    info = (approval.payload or {}).get("direct_access")
    if (
        approval.action_type != "tool_send"
        or not isinstance(info, dict)
        or info.get("decider") != "member"
        or info.get("tool_key")
    ):
        return False
    scope = info.get("web_scope")
    return isinstance(scope, str) and bool(scope)


def department_after_person(approval: ApprovalRequest) -> uuid.UUID | None:
    """The department whose approvers decide a held direct write AFTER its
    person approved it, or None. A department's own policy only adds a gate
    (§1): the person's card comes first, then -- on their approval -- this
    department's (`approvals.service.decide_approval`). None for every card
    but the person's stage of such a write."""
    info = (approval.payload or {}).get("direct_access")
    if (
        approval.action_type != "tool_send"
        or not isinstance(info, dict)
        or info.get("decider") != "member"
        or not info.get("department_id")
    ):
        return None
    try:
        return uuid.UUID(str(info.get("department_id")))
    except ValueError:
        return None


def _department_stages_pending() -> Select[tuple[uuid.UUID]]:
    """The person's cards (ids) a still-pending department stage follows."""
    stage = aliased(ApprovalRequest)
    return select(
        cast(stage.payload["direct_access"]["member_approval_id"].astext, PG_UUID(as_uuid=True))
    ).where(
        stage.action_type == "tool_send",
        stage.status == "pending",
        stage.payload["direct_access"]["decider"].astext == "department",
        stage.payload["direct_access"]["member_approval_id"].astext.isnot(None),
    )


def _owned_clause() -> ColumnElement[bool]:
    """`is_member_owned`, in SQL. `coalesce` because `->>` on a missing key is
    NULL, and `NOT (x OR NULL)` is NULL -- which would hide every ordinary
    approval from every queue."""
    return or_(
        ApprovalRequest.action_type == DIRECT_ACCESS_ACTION,
        func.coalesce(ApprovalRequest.payload["direct_access"]["decider"].astext, "") == "member",
    )


def owned_by(member_id: uuid.UUID) -> ColumnElement[bool]:
    return and_(
        _owned_clause(),
        ApprovalRequest.payload["direct_access"]["member_id"].astext == str(member_id),
    )


def is_personal_card(action_type: str, *, department_kind: str | None) -> bool:
    """A card a personal department files for its owner alone (spec A4): every
    kind but `ADMIN_KEPT_ACTIONS`. Its title, detail and payload are what the
    owner's agent was doing, so no grant -- `approval:view_any`,
    `approval:decide_any`, `all_departments` -- reaches it."""
    return department_kind == DEPARTMENT_KIND_PERSONAL and action_type not in ADMIN_KEPT_ACTIONS


def personal_owner_of(
    row: ApprovalRequest, *, department_kind: str | None, owner_member_id: uuid.UUID | None
) -> uuid.UUID | None:
    """The member who alone sees and decides this card because it is a
    personal department's (`is_personal_card`): the department's
    `owner_member_id`. None for every other card (an `ADMIN_KEPT_ACTIONS` one
    included) -- and for a personal card with no owner, which therefore nobody
    sees (fail closed, like an owned card whose member cannot be read:
    `direct_access_owner`)."""
    if not is_personal_card(row.action_type, department_kind=department_kind):
        return None
    return owner_member_id


async def admin_kept_approval_ids(
    db: AsyncSession, approval_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of these cards are `ADMIN_KEPT_ACTIONS` ones, for the audit
    reader deciding whether a decision line's reason stays with the admins
    (ruling T4-4). Ids and the kind only -- nothing of the card is returned --
    so no reader scope applies. An id that resolves to nothing is simply not
    in the answer, which keeps its reason stripped (fail closed)."""
    if not approval_ids:
        return set()
    rows = await db.execute(
        select(ApprovalRequest.id).where(
            one_of(ApprovalRequest.id, approval_ids),
            ApprovalRequest.action_type.in_(ADMIN_KEPT_ACTIONS),
        )
    )
    return set(rows.scalars().all())


def private_to_caller(scope: DepartmentScope) -> ColumnElement[bool]:
    """`is_private_to` over `approval_request`, for `visible_approvals`: a
    personal department's card that this caller does not own, the admins'
    `ADMIN_KEPT_ACTIONS` aside. `department_id IS NOT NULL` first, because
    `NULL IN (...)` is NULL and `NOT NULL` would hide the tenant-wide budget
    incident from everybody."""
    return and_(
        ApprovalRequest.department_id.isnot(None),
        ApprovalRequest.action_type.not_in(ADMIN_KEPT_ACTIONS),
        ApprovalRequest.department_id.in_(private_department_ids(scope)),
    )


async def card_department(
    db: AsyncSession, department_id: uuid.UUID | None
) -> tuple[str | None, uuid.UUID | None]:
    """`(kind, owner_member_id)` of the department a card is filed in, read
    from the database (soft-deleted departments included: their history stays
    private). `(None, None)` for a tenant-wide card or an unreadable one."""
    if department_id is None:
        return None, None
    found = (
        await db.execute(
            select(Department.kind, Department.owner_member_id).where(
                Department.id == department_id
            )
        )
    ).one_or_none()
    if found is None:
        return None, None
    return found[0], found[1]


async def private_card(db: AsyncSession, row: ApprovalRequest, *, actor: DecisionActor) -> bool:
    """Whether this card is a personal department's that the actor does not
    own -- the one question `load_for_actor` and `decide_approval` ask BEFORE
    the department term, so neither `may_view` nor `may_decide` (both True for
    anybody unrestricted) can override ownership. Owned means
    `scope.personal_owned` (`is_private_to`): the owner, seated, and present."""
    kind, owner_member_id = await card_department(db, row.department_id)
    if not is_personal_card(row.action_type, department_kind=kind):
        return False
    owner = personal_owner_of(row, department_kind=kind, owner_member_id=owner_member_id)
    return (
        owner is None
        or owner != actor.member.id
        or is_private_to(actor.scope, kind=kind, department_id=row.department_id)
    )


def visible_to(
    actor: DecisionActor, *, department_id: uuid.UUID | None = None
) -> ColumnElement[bool]:
    """The cards this actor may see, as a predicate over `approval_request`:
    the one term `visible_approvals` and `decided_flow_cards` share. With
    `department_id` it narrows to that department and never widens."""
    scope = actor.scope
    # A member-owned card (`is_member_owned`) is its owner's alone, from any
    # seat or none, and nobody else's -- not the department it is filed in,
    # not the unrestricted. Every other approval follows the department term.
    mine = owned_by(actor.member.id)
    if department_id is not None:
        if not scope.may_view(department_id):
            return false()
        departmental: ColumnElement[bool] | None = ApprovalRequest.department_id == department_id
        # The department picker narrows to one department; the person's own
        # cards belong to none.
        mine = and_(mine, ApprovalRequest.department_id == department_id)
    elif scope.is_unrestricted:
        # No department predicate at all. This is the ONLY way `department_id IS
        # NULL` -- the tenant-scope budget incident -- is ever visible to anybody,
        # and `viewable` is empty for an unrestricted caller by design, so a
        # filter built from it would show a CEO nothing.
        departmental = None
    elif scope.viewable:
        departmental = ApprovalRequest.department_id.in_(scope.viewable)
    else:
        # Seatless: nothing departmental -- `IN ()` is never built -- only own cards.
        departmental = false()
    # A personal department's card is its owner's alone (spec A4): no
    # unrestricted branch, no department picker and no seat reaches it for
    # anybody else. The owner sees it through their own seat (`departmental`).
    others = and_(not_(_owned_clause()), not_(private_to_caller(scope)))
    return or_(mine, others if departmental is None else and_(others, departmental))


#: How a flow's approval card can have closed.
DECIDED_FLOW_STATUSES = ("approved", "rejected", "expired")


async def decided_flow_cards(
    db: AsyncSession, approval_ids: Collection[uuid.UUID], *, actor: DecisionActor
) -> list[tuple[uuid.UUID, str, dt.datetime | None, str | None, str | None]]:
    """How each of these closed cards was decided, for a flow run's view:
    `(id, status, decided_at, reason, decider's display name)`, only for the
    cards this actor may see (`visible_to`), and the reason only where they may
    read what the card says (`approvals.content`). Nothing else of a card is
    read out.

    `visible_to`'s `mine` branch applies here as in the inbox: the owner of a
    member-owned card sees its decision even without `approval:view`, which
    is intended -- it is their own card. The tenant is written out as well as
    left to RLS, as defence in depth."""
    if not approval_ids:
        return []
    # Imported here: it reads what the runs behind the cards touched, which
    # reaches back into this module.
    from oc8.approvals.content import hidden_cards

    found = await db.execute(
        select(ApprovalRequest, OrgMember.display_name)
        .outerjoin(OrgMember, OrgMember.id == ApprovalRequest.decided_by)
        .where(
            ApprovalRequest.tenant_id == actor.member.tenant_id,
            one_of(ApprovalRequest.id, approval_ids),
            ApprovalRequest.status.in_(DECIDED_FLOW_STATUSES),
            visible_to(actor),
        )
    )
    rows = [(row[0], row[1]) for row in found]
    hidden = await hidden_cards(db, [card for card, _ in rows], reader=actor)
    return [
        (card.id, card.status, card.decided_at, None if card.id in hidden else card.reason, name)
        for card, name in rows
    ]


async def cards_told_of(
    db: AsyncSession, approval_ids: Collection[uuid.UUID], *, tenant_id: uuid.UUID
) -> list[ApprovalRequest]:
    """The cards somebody's notifications or the audit log are about, to ask
    which of their words are for the reader (`approvals.content`). Never shown
    from here."""
    if not approval_ids:
        return []
    rows = await db.scalars(
        select(ApprovalRequest).where(
            one_of(ApprovalRequest.id, approval_ids), ApprovalRequest.tenant_id == tenant_id
        )
    )
    return list(rows)


async def visible_flow_cards(
    db: AsyncSession, approval_ids: Collection[uuid.UUID], *, actor: DecisionActor
) -> set[uuid.UUID]:
    """Which of these flow cards this actor may see (`visible_to`, as the
    inbox and `decided_flow_cards` decide it), in one query: a flow run's
    view offers to open a pending card in My work only to them. Only ids are
    read out; the tenant is written out as well as left to RLS."""
    if not approval_ids:
        return set()
    rows = await db.execute(
        select(ApprovalRequest.id).where(
            ApprovalRequest.tenant_id == actor.member.tenant_id,
            one_of(ApprovalRequest.id, approval_ids),
            visible_to(actor),
        )
    )
    return {row[0] for row in rows}


async def visible_approvals(
    db: AsyncSession,
    *,
    actor: DecisionActor,
    status: str,
    department_id: uuid.UUID | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[ApprovalRequest]:
    """The approvals this actor may see, newest first.

    `actor` is keyword-only with no default for the same reason it is on
    `decide_approval`: a caller that could omit it is a caller that lists the
    whole tenant, and nothing would fail.

    `department_id` INTERSECTS the scope and never widens it. It is a filter over
    what you may already see -- the department picker an admin gets on the screen
    -- so asking for somebody else's department returns nothing rather than 403,
    because a 403 there would answer "does that department exist".
    """
    stmt = select(ApprovalRequest).where(
        ApprovalRequest.status == status, visible_to(actor, department_id=department_id)
    )

    # `id` breaks the tie. `created_at` defaults to `now()`, which in Postgres is
    # TRANSACTION start time, so several approvals raised inside one request --
    # a held tool call and the budget incident that fired on the same step --
    # share it to the microsecond, and their relative order is then whatever the
    # plan happens to emit. Ids are uuid7 and time-ordered, so this is the same
    # "newest" measured by a finer clock, and it is stable between two requests.
    stmt = stmt.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc()).limit(
        max(1, min(limit, MAX_LIMIT))
    )
    return list((await db.execute(stmt)).scalars().all())


async def avg_wait_ms(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    date_from: dt.datetime | None = None,
    date_to: dt.datetime | None = None,
) -> int | None:
    """Average time a DECIDED approval sat waiting for a human, in milliseconds.

    Not actor-scoped like `visible_approvals`/`load_for_actor` above: this is a
    single SQL-side `AVG(decided_at - created_at)` over `tenant_id`/`agent_id`/
    `department_id`/a date range -- no individual `ApprovalRequest` row, nor any
    field off one, ever reaches a caller. `kpis.aggregate.compute_kpis` is the
    one caller (its `statistics:view`-gated `GET /kpis` is deliberately
    tenant-wide, api/v1/kpis.py's own docstring), and this function lives here
    rather than beside it because this module is the one
    `tests/approvals/test_reads_go_through_the_scoped_repository.py` allows to
    load `ApprovalRequest` at all -- see that file's own docstring on why.

    Scoped by `ApprovalRequest.department_id` DIRECTLY, never by a join through
    `Agent.department_id` (spec §1.3): that column is denormalised at raise time
    precisely so moving an agent between departments does not drag its
    approvals into a queue nobody there was ever asked about.

    Undecided requests are excluded, so a scope where nothing has been decided
    returns `None` rather than `0`.
    """
    conditions: list[ColumnElement[bool]] = [
        ApprovalRequest.tenant_id == tenant_id,
        ApprovalRequest.decided_at.isnot(None),
    ]
    if agent_id is not None:
        conditions.append(ApprovalRequest.agent_id == agent_id)
    if department_id is not None:
        conditions.append(ApprovalRequest.department_id == department_id)
    if date_from is not None:
        conditions.append(ApprovalRequest.created_at >= date_from)
    if date_to is not None:
        conditions.append(ApprovalRequest.created_at <= date_to)
    wait_ms = extract("epoch", ApprovalRequest.decided_at - ApprovalRequest.created_at) * 1000
    stmt = select(func.avg(wait_ms)).where(*conditions)
    value = (await db.execute(stmt)).scalar_one()
    if value is None:
        return None
    return round(float(value))


async def load_for_actor(
    db: AsyncSession, approval_id: uuid.UUID, *, actor: DecisionActor
) -> ApprovalRequest | None:
    """One approval, or `None` for BOTH "no such row" and "not yours".

    The caller 404s on either without telling them apart. That is the oracle
    guard: `AlreadyDecided`'s 409 carries the status and the time it was decided,
    and the realtime socket still announces `approval.created` tenant-wide
    (§10 item 5), so a caller holding ids off it could otherwise ask this
    endpoint which of them exist and when they were answered. The scope is
    therefore resolved BEFORE the row's state is examined.

    An explicit `select()` and never `db.get`: `Session.get` returns an
    already-loaded instance out of the identity map without issuing SQL, and this
    load is a security boundary -- one whose answer must come from the database
    and from this transaction's RLS binding, not from whatever the session
    happens to have seen earlier in the request.
    """
    row = (
        await db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if is_member_owned(row):
        return row if direct_access_owner(row) == actor.member.id else None
    # Before `may_view`, which answers True for anybody unrestricted: a
    # personal department's card is its owner's alone (`private_card`).
    if await private_card(db, row, actor=actor):
        return None
    if not actor.scope.may_view(row.department_id):
        return None
    return row


async def member_direct_access_cards(
    db: AsyncSession, *, member_id: uuid.UUID, session_id: uuid.UUID | None = None
) -> list[ApprovalRequest]:
    """A member's own direct-access cards, oldest first: the ones the member
    decides (`decider == "member"`, filed under their id) that are still pending,
    back a live grant, or -- approved -- wait for the department that decides
    after them (`awaiting_department`) or were answered by running a fitting
    agent (`chosen_agent`) in a conversation of theirs that still exists --
    that note belongs to its chat and goes with it. `session_id` narrows the
    list to one conversation. Never another member's, from any seat, and
    never the department's own card."""
    from oc8.models.chat import ChatSession
    from oc8.models.direct_access import DirectAccessGrant, grant_counts

    card_session = ApprovalRequest.payload["direct_access"]["session_id"].astext
    own_live_chat = (
        select(ChatSession.id)
        .where(
            cast(ChatSession.id, Text) == card_session,
            ChatSession.member_id == member_id,
        )
        .exists()
    )

    live_grants = select(DirectAccessGrant.approval_id).where(
        DirectAccessGrant.member_id == member_id,
        grant_counts(),
    )
    decided_by_member = (
        func.coalesce(ApprovalRequest.payload["direct_access"]["decider"].astext, "") == "member"
    )
    stmt = (
        select(ApprovalRequest)
        .where(
            owned_by(member_id),
            decided_by_member,
            or_(
                ApprovalRequest.status == "pending",
                ApprovalRequest.id.in_(live_grants),
                and_(
                    ApprovalRequest.status == "approved",
                    ApprovalRequest.id.in_(_department_stages_pending()),
                ),
                # Answered by running a fitting agent: the card says it is on
                # it after a reload, and offers nothing to click again.
                and_(
                    ApprovalRequest.status == "approved",
                    ApprovalRequest.payload["direct_access"].has_key("chosen_agent"),
                    own_live_chat,
                ),
            ),
        )
        .order_by(ApprovalRequest.created_at)
    )
    if session_id is not None:
        stmt = stmt.where(card_session == str(session_id))
    return list((await db.execute(stmt)).scalars().all())


async def awaiting_department(db: AsyncSession, approval_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of these person's cards the person approved and a department's
    approvers still have to decide. Only the ids: nothing of the department's
    card reaches the person."""
    if not approval_ids:
        return set()
    stmt = select(ApprovalRequest.id).where(
        one_of(ApprovalRequest.id, approval_ids),
        ApprovalRequest.status == "approved",
        ApprovalRequest.id.in_(_department_stages_pending()),
    )
    return set((await db.execute(stmt)).scalars().all())


async def load_direct_access_card(
    db: AsyncSession, approval_id: uuid.UUID, *, member_id: uuid.UUID
) -> ApprovalRequest | None:
    """One direct-access card, or None for both "no such row" and "not this
    member's". An explicit select, never `db.get` (identity-map answer)."""
    row = (
        await db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or direct_access_owner(row) != member_id:
        return None
    return row


async def pending_member_cards_of_run(
    db: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID
) -> list[ApprovalRequest]:
    """The person's pending held-write cards (`tool_send`, `decider ==
    "member"`) this run is parked on, oldest first, locked.

    No actor: the executor asks right after the park, to let a person's own
    "always allow" rule answer (`approvals.allow_rules.auto_decide_by_rules`),
    which re-checks the owner itself. `SKIP LOCKED` because the executor
    already holds the run row: a card somebody is deciding right now is
    theirs to finish, and waiting on its lock here would invert the lock
    order (approval row before agent_run) that `decide_approval` takes."""
    stmt = (
        select(ApprovalRequest)
        .where(
            ApprovalRequest.task_id == task_id,
            ApprovalRequest.action_type == "tool_send",
            ApprovalRequest.status == "pending",
            ApprovalRequest.payload["run_id"].astext == str(run_id),
            func.coalesce(ApprovalRequest.payload["direct_access"]["decider"].astext, "")
            == "member",
        )
        .order_by(ApprovalRequest.created_at, ApprovalRequest.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


#: What the reason of a card answered by an "always allow" rule starts with
#: (`approvals.allow_rules`).
RULE_REASON: Final = "always-allow rule "
#: The payload key of a card a rule left to the person because the call
#: repeats, and what it then says on a messenger; a page has words of its own.
RULE_LIMIT_KEY: Final = "rule_limit_reached"
RULE_LIMIT_TEXT: Final = "Answered by your rule three times already, the call repeats."


async def rule_answers_to_same_call(
    db: AsyncSession, *, approval: ApprovalRequest, run_id: uuid.UUID
) -> int:
    """How often a rule has approved this very call -- same tool, system and
    arguments -- in this run. Read off the run's cards, so it holds over all
    its legs; what the person approved themselves is not counted.

    No actor: asked for `approvals.allow_rules.auto_decide_by_rules` only."""
    payload = approval.payload or {}
    stmt = (
        select(func.count())
        .select_from(ApprovalRequest)
        .where(
            ApprovalRequest.task_id == approval.task_id,
            ApprovalRequest.action_type == "tool_send",
            ApprovalRequest.status == "approved",
            ApprovalRequest.reason.startswith(RULE_REASON),
            ApprovalRequest.payload["run_id"].astext == str(run_id),
            ApprovalRequest.payload["tool"].astext == str(payload.get("tool")),
            ApprovalRequest.payload["connection_id"].astext.is_not_distinct_from(
                payload.get("connection_id")
            ),
            ApprovalRequest.payload["arguments"] == literal(payload.get("arguments"), JSONB),
            func.coalesce(ApprovalRequest.payload["direct_access"]["decider"].astext, "")
            == "member",
        )
    )
    return int(await db.scalar(stmt) or 0)


async def others_of_a_rules_run(
    db: AsyncSession, *, tenant_id: uuid.UUID, approval_id: uuid.UUID
) -> list[uuid.UUID]:
    """The other approved tool cards of the run, when a rule gave this approval; none when a
    person did.

    No actor: asked before a call runs (`agent.tool_idempotency`)."""
    card, given = ApprovalRequest, aliased(ApprovalRequest)
    return list(
        await db.scalars(
            select(card.id)
            .join(
                given,
                and_(
                    given.id == approval_id,
                    given.tenant_id == tenant_id,
                    given.reason.startswith(RULE_REASON),
                    given.task_id == card.task_id,
                    given.payload["run_id"].astext == card.payload["run_id"].astext,
                ),
            )
            .where(
                card.tenant_id == tenant_id,
                card.id != approval_id,
                card.action_type == "tool_send",
                card.status == "approved",
            )
        )
    )


async def approved_awaiting_result(
    db: AsyncSession, *, tenant_id: uuid.UUID, task_id: uuid.UUID
) -> list[ApprovalRequest]:
    """A task's approved approvals that have no result link yet.

    No actor: the agent runtime reads its own task's approvals right after the
    approved call ran, to note the record it produced (spec §5 item 5). No
    human sees anything through this.
    """
    stmt = select(ApprovalRequest).where(
        ApprovalRequest.tenant_id == tenant_id,
        ApprovalRequest.task_id == task_id,
        ApprovalRequest.status == "approved",
        ApprovalRequest.result_url.is_(None),
    )
    return list((await db.execute(stmt)).scalars().all())


async def lists_preview(
    db: AsyncSession, *, tenant_id: uuid.UUID, run_id: uuid.UUID, file_id: uuid.UUID
) -> bool:
    """Whether a held call the run raised lists this file among the page
    images oc8 rendered of the files it sends (`payload.previews`, a map of
    file id to page ids, `oc8.previews.card`). The cards are the ledger of
    preview images; this answers yes or no and returns nothing of any card
    -- whether the caller may see the image is the file's own access rule."""
    found = (
        await db.execute(
            select(ApprovalRequest.id)
            .where(
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.action_type == "tool_send",
                ApprovalRequest.payload["run_id"].astext == str(run_id),
                func.jsonb_path_exists(
                    ApprovalRequest.payload,
                    cast("$.previews.*[*] ? (@ == $id)", JSONPATH),
                    func.jsonb_build_object("id", str(file_id)),
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None


async def cards_listing_file(
    db: AsyncSession, *, actor: DecisionActor, file_id: uuid.UUID
) -> list[ApprovalRequest]:
    """The held calls `actor` may see (`visible_to`) that name this file: as
    one the call sends, or as a page oc8 rendered of one. The caller still
    asks whether the actor may decide one, and whether it LISTS the file
    (`previews.card.listed_file_ids`)."""
    rows = await db.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.tenant_id == actor.member.tenant_id,
            ApprovalRequest.action_type == "tool_send",
            func.jsonb_path_exists(
                ApprovalRequest.payload,
                cast("$ ? (@.files[*].file_id == $id || @.previews.*[*] == $id)", JSONPATH),
                func.jsonb_build_object("id", str(file_id)),
            ),
            visible_to(actor),
        )
    )
    return list(rows.scalars())


async def pending_card_locked(
    db: AsyncSession, *, tenant_id: uuid.UUID, approval_id: uuid.UUID
) -> bool:
    """Lock the card for the rest of the transaction when it is still
    pending; False (and no lock worth having) once it is decided. A decision
    takes the same row lock (`decide_approval`), so the two serialise."""
    found = (
        await db.execute(
            select(ApprovalRequest.id)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.status == "pending",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    return found is not None


async def merge_pending_payload(
    db: AsyncSession, *, tenant_id: uuid.UUID, approval_id: uuid.UUID, merge: dict[str, Any]
) -> ApprovalRequest | None:
    """Merge `merge` into the payload's top-level keys (`payload || merge`)
    of a card that is still pending, in one statement; the card as written,
    or None when it is decided (then nothing is written). For what a card
    shows that arrives after it is raised -- its file previews -- never for
    anything a decision reads."""
    return (
        await db.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.status == "pending",
            )
            .values(
                payload=ApprovalRequest.payload.op("||")(
                    bindparam("payload_merge", merge, type_=JSONB)
                )
            )
            .returning(ApprovalRequest)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
    ).scalar_one_or_none()


#: Payload key of an approved card whose call was not made, as its system had
#: been renamed or removed since.
SYSTEM_CHANGED: Final = "system_changed"
#: Payload key: the name the held call's system had when the card was raised.
HELD_ON_NAME: Final = "connection_name"
#: Payload key of a card that names no run for a decision to go on with: the one whose words
#: it says. Who may read them, and how sensitive they are, goes by what that has read.
SAID_BY_RUN: Final = "said_by_run"


#: Cards about a proposal its person was shown in full and sent off themselves
#: (`copilot.builder.request_builder_approval`): who decides it reads it, whatever the run
#: that worded it had read. Its `SAID_BY_RUN` counts for the class on a channel, for what a
#: model is told and for the backup.
SENT_BY_ITS_PERSON: Final = frozenset({"copilot.agent_builder"})


def run_behind(payload: Mapping[str, Any]) -> uuid.UUID | None:
    """The run a card's words are from, as the card names it."""
    return uuid_or_none(payload.get("run_id")) or uuid_or_none(payload.get(SAID_BY_RUN))


async def note_system_changed(
    db: AsyncSession, *, tenant_id: uuid.UUID, approval_id: uuid.UUID
) -> ApprovalRequest | None:
    """Mark the approved card with `SYSTEM_CHANGED`, in one statement; the
    card, or None when it is marked already or is no approved one. No actor:
    the runtime notes it for the call it just refused."""
    return (
        await db.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.status == "approved",
                ~ApprovalRequest.payload.has_key(SYSTEM_CHANGED),
            )
            .values(
                payload=ApprovalRequest.payload.op("||")(
                    bindparam("payload_merge", {SYSTEM_CHANGED: True}, type_=JSONB)
                )
            )
            .returning(ApprovalRequest)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
    ).scalar_one_or_none()


async def card_rule_bridges(db: AsyncSession, *, agent_id: uuid.UUID) -> list[ApprovalRequest]:
    """The agent's approved cards whose "Immer erlauben" rule waited in the
    working copy and gave the person a personal approval meanwhile
    (`payload["card_rule"]`, `guardrails.card_rule`), locked.

    No actor: a publish asks, to revoke those personal approvals once the
    rule itself is in effect. Nothing about a card is shown to anyone."""
    stmt = (
        select(ApprovalRequest)
        .where(
            ApprovalRequest.agent_id == agent_id,
            ApprovalRequest.status == "approved",
            ApprovalRequest.payload.has_key("card_rule"),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def connections_of_cards(
    db: AsyncSession, approval_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, str | None]:
    """By card, the id of the connection its call was held on, as stored. A
    card that is gone is left out.

    No actor: the rules and suggestions made from cards ask
    (`guardrails.card_rule.cards_of_another`). Nothing else is read out."""
    if not approval_ids:
        return {}
    rows = await db.execute(
        select(ApprovalRequest.id, ApprovalRequest.payload["connection_id"].astext).where(
            one_of(ApprovalRequest.id, approval_ids)
        )
    )
    return dict(rows.tuples().all())


#: The statuses a decision leaves a card in (an expired card was not decided).
DECIDED_STATUSES: tuple[str, ...] = ("approved", "rejected")


async def decided_tool_card(db: AsyncSession, *, approval_id: uuid.UUID) -> ApprovalRequest | None:
    """The decided held-call card `approval_id` (`tool_send`, approved or
    rejected), or None.

    No actor: the agent's learning reads it after the decision committed, in
    the background (`learning.rule_signals`). Nothing about a card is shown
    to anyone."""
    return (
        await db.execute(
            select(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.action_type == "tool_send",
                ApprovalRequest.status.in_(DECIDED_STATUSES),
            )
        )
    ).scalar_one_or_none()


async def decided_tool_cards(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_ids: Collection[uuid.UUID],
    card_ids: Collection[uuid.UUID] = (),
    connection_id: uuid.UUID | None = None,
    naming: tuple[Collection[str], Collection[str]] = ((), ()),
    tools: Collection[str] = (),
    since: dt.datetime | None = None,
) -> list[ApprovalRequest]:
    """The held-call cards a person decided that one of the runs raised, that are
    among `card_ids`, that name one of the records (`naming`: the arguments that hold an id, and the
    ids), or that hold a call of one of the `tools`.

    No actor: the map of records (`world.touches`) notes who decided what about
    a record. Who sees that is decided there, by the record and by what the run
    had read."""
    payload = ApprovalRequest.payload
    fields, ids = naming
    any_of = [
        one_of(payload["run_id"].astext, [str(run_id) for run_id in run_ids]),
        one_of(ApprovalRequest.id, card_ids),
        one_of(payload["tool"].astext, tools),
        *(one_of(payload["arguments"][name].astext, ids) for name in fields),
    ]
    stmt = select(ApprovalRequest).where(
        ApprovalRequest.tenant_id == tenant_id,
        ApprovalRequest.action_type == "tool_send",
        ApprovalRequest.status.in_(DECIDED_STATUSES),
        ApprovalRequest.decided_by.is_not(None),
        or_(*any_of),
    )
    if connection_id is not None:
        stmt = stmt.where(payload["connection_id"].astext == str(connection_id))
    if since is not None:
        stmt = stmt.where(ApprovalRequest.decided_at > since)
    # Read again: the session of a run may hold the card as it raised it.
    stmt = stmt.execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


async def pending_tool_cards(
    db: AsyncSession,
    *,
    actor: DecisionActor,
    connection_id: uuid.UUID,
    naming: tuple[Collection[str], Collection[str]],
    tools: Collection[str],
) -> list[ApprovalRequest]:
    """The waiting held-call cards of a connection that this actor may see, the one that
    waits longest first: those that name one of the records, or hold a call of one of the
    `tools`, as for `decided_tool_cards`."""
    payload = ApprovalRequest.payload
    fields, ids = naming
    any_of = [
        one_of(payload["tool"].astext, tools),
        *(one_of(payload["arguments"][name].astext, ids) for name in fields),
    ]
    found = await db.scalars(
        select(ApprovalRequest)
        .where(
            ApprovalRequest.status == "pending",
            ApprovalRequest.action_type == "tool_send",
            payload["connection_id"].astext == str(connection_id),
            or_(*any_of),
            visible_to(actor),
        )
        .order_by(ApprovalRequest.created_at, ApprovalRequest.id)
    )
    return list(found)


async def tool_cards_decided_after(
    db: AsyncSession, *, tenant_id: uuid.UUID, after: tuple[dt.datetime, uuid.UUID], limit: int
) -> list[tuple[dt.datetime, uuid.UUID]]:
    """When and which: the next held-call cards people decided, in the order of
    time and id, `after` the last one seen. No actor, as `decided_tool_cards`."""
    when = ApprovalRequest.decided_at
    found = await db.execute(
        select(when, ApprovalRequest.id)
        .where(
            ApprovalRequest.tenant_id == tenant_id,
            ApprovalRequest.action_type == "tool_send",
            ApprovalRequest.status.in_(DECIDED_STATUSES),
            ApprovalRequest.decided_by.is_not(None),
            tuple_(when, ApprovalRequest.id) > after,
        )
        .order_by(when, ApprovalRequest.id)
        .limit(limit)
    )
    return [(at, card_id) for at, card_id in found if at is not None]
