"""The only legal way to load or list an `Agent` for a human's departmental
READ (§0.B of the department-scoped-agent-authority design).

Modelled directly on `approvals/repo.py` -- see that module's docstring for why
a funnel exists at all rather than a discipline every future screen is expected
to remember on its own. `tests/agents/test_reads_go_through_the_scoped_
repository.py` is the sweep that makes walking around this file, for `Agent` or
`Department`, a decision somebody has to write a sentence for rather than a
typo nobody notices.

`tenant_wide` is a caller-resolved flag and deliberately NOT `scope.
is_unrestricted`: the latter is `approval:view_any`, an auditor's grant that has
nothing to do with reading agents. The caller (a route behind `require_
departmental(perm(AGENT, VIEW))`, once wired) resolves `tenant_wide` itself from
`perm(AGENT, VIEW) in authority.tenant_wide` -- the same RESOLVED-permission read
every other gate in this codebase uses, never `role_has(...)`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Select, and_, false, func, not_, or_, select, true

from oc8.authz.authority import authority_for_principal, tenant_wide_read
from oc8.authz.permissions import (
    AGENT,
    DEPARTMENT_SCOPABLE,
    RUN,
    RUN_CONTROL,
    RUN_START,
    VIEW,
    perm,
)
from oc8.copilot.privacy import oscar_agent_ids, others_oscar_run
from oc8.db.lists import one_of
from oc8.departments.repo import personal_reachable, private_department_ids
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, Agent, Department
from oc8.models.run import AgentRun

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Collection

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.authz.authority import Authority
    from oc8.authz.scope import DepartmentScope, HumanActor


async def visible_agents(
    db: AsyncSession,
    *,
    scope: DepartmentScope,
    tenant_wide: bool,
    department_id: uuid.UUID | None = None,
    search: str | None = None,
    status: str | None = None,
    group_by: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    include_archived: bool = False,
) -> tuple[list[Agent], int]:
    """Every agent this caller may see, plus a total count for the Design System
    Consistency plan's uniform search/filter/group/pagination contract (spec
    §1.1). Returns `(rows, total_count)`; a caller that omits `limit` gets
    every visible row, ordered as before (oldest first, or grouped), with
    `total_count == len(rows)` -- there is no page to count against.

    `department_id` INTERSECTS the scope and never widens it -- the department
    picker on the screen, not a second door. Asking for a department outside
    scope returns `([], 0)`, never a 403: a 403 there would confirm that
    department exists to a caller who has no business finding out.

    Empty scope and not tenant-wide returns `([], 0)` before any statement is
    built, same shape as `approvals/repo.py::visible_approvals` -- `WHERE
    department_id IN ()` is not valid SQL, so skipping the filter when the set
    is empty is the natural way to write this, and it fails OPEN (every agent
    in the tenant) if written that way. The early return is what keeps it
    failing CLOSED instead.

    The tenant Assistant is never listed. It is auto-provisioned, has no
    configurable anything, and is reached through its own door (`GET /assistant`,
    which looks it up by the flag and not through here) -- so on every screen a
    person browses agents on it is one more row they cannot act on and are
    invited to try. Filtered here rather than on each screen because this
    function is the single funnel every one of those screens goes through
    (`tests/agents/test_reads_go_through_the_scoped_repository.py`).

    An agent in a `personal` department is listed only when that department is
    in `scope.viewable` -- its owner's seat -- and never merely because the
    caller reads every department tenant-wide.
    """
    if not tenant_wide and not scope.viewable:
        return [], 0

    # Deferred import: oc8.api.v1._listquery lives under the api package, whose
    # __init__ aggregates oc8.api.v1.agents, which imports this module --
    # a top-level import here would be a circular import on any entry point
    # that reaches this module before oc8.api.v1 (e.g. the Copilot control
    # tools). Resolved once, at first call.
    from oc8.api.v1._listquery import apply_group_order, apply_search, paginate

    stmt = select(Agent).where(Agent.is_tenant_assistant.is_(False))
    # Personal departments the caller holds no seat in. Applied always -- a
    # tenant-wide read does not reach into somebody's personal department -- and
    # before pagination, so `total_count` stays true. Fails closed: an empty
    # `scope.viewable` renders `NOT IN` as always-true, which excludes EVERY
    # personal department rather than none.
    foreign_personal = select(Department.id).where(
        Department.kind == DEPARTMENT_KIND_PERSONAL,
        Department.id.not_in(scope.viewable),
    )
    stmt = stmt.where(Agent.department_id.not_in(foreign_personal))
    if not include_archived:
        stmt = stmt.where(Agent.deleted_at.is_(None))
    if not tenant_wide:
        stmt = stmt.where(Agent.department_id.in_(scope.viewable))

    if department_id is not None:
        if not (tenant_wide or department_id in scope.viewable):
            return [], 0
        stmt = stmt.where(Agent.department_id == department_id)

    if status:
        stmt = stmt.where(Agent.status == status)

    stmt = apply_search(stmt, model=Agent, columns=[Agent.name, Agent.role_title], search=search)
    if group_by == "departmentId":
        # Groups a person can read: their personal department first, then the
        # others by name, agents with no department last. Ordered here (not in
        # the UI) so every page continues the same sequence. Department.id and
        # Agent.id are the stable tiebreaks.
        stmt = stmt.outerjoin(Department, Department.id == Agent.department_id).order_by(
            (Department.kind == DEPARTMENT_KIND_PERSONAL).desc().nulls_last(),
            func.lower(Department.name).asc().nulls_last(),
            Agent.department_id,
            Agent.created_at,
            Agent.id,
        )
    else:
        stmt = apply_group_order(
            stmt,
            model=Agent,
            group_by=group_by,
            group_fields={"departmentId": Agent.department_id, "status": Agent.status},
            default_order=Agent.created_at,
        )
    if limit is None:
        rows = list((await db.execute(stmt)).scalars().all())
        return rows, len(rows)
    return await paginate(db, stmt, limit=limit, offset=offset)


async def visible_agent(
    db: AsyncSession,
    *,
    scope: DepartmentScope,
    tenant_wide: bool,
    agent_id: uuid.UUID,
    include_tenant_assistant: bool = False,
    member_id: uuid.UUID | None = None,
    manage_all: bool = False,
    include_archived: bool = False,
) -> Agent | None:
    """One agent, or `None` for BOTH "no such row" and "exists outside scope".

    The caller 404s on either without telling them apart -- the same oracle
    guard `approvals/repo.py::load_for_actor` documents, applied here so a
    seat-holder who has plainly seen her own department cannot use a foreign
    agent id to learn whether it exists.

    An explicit `select()` rather than `db.get()`, and for the same reason that
    module gives: this load is a security boundary, and `Session.get` can return
    an already-loaded instance out of the identity map without issuing SQL at
    all -- the one thing a boundary check must never skip.

    `include_tenant_assistant` is off by default, matching `visible_agents`: the
    Assistant is not something a person manages, so every agent screen 404s on
    it. Exactly one caller passes True -- `oc8/chat/reach.py`'s
    `reachable_chat_agent` (behind `POST /chat/sessions`, the chat model routes
    and the realtime socket), and only once it has established that the caller
    holds `copilot:use` tenant-wide; it then returns the row only if it IS the
    tenant's Assistant. It is a parameter and not a second function
    so the sweep in `tests/agents/test_reads_go_through_the_scoped_repository.py`
    keeps covering the one door that can see it.

    An agent in a `personal` department follows the same allowlist as
    `departments.repo.visible_department` (S1/S2): it is returned only to a
    caller seated there (`scope.viewable`, the owner's seat), to the owner
    (`member_id`), or to a holder of tenant-wide `department:manage`
    (`manage_all`). Tenant-wide READ alone never reaches it, and both
    parameters default to "no", so a caller that passes neither fails closed.

    `include_archived` also returns an archived agent under the same rules,
    for a caller that must tell "not yours" (404) from "archived" itself --
    the hire of a copy (`template_source`).
    """
    stmt = (
        select(Agent, Department.kind, Department.owner_member_id)
        .join(Department, Department.id == Agent.department_id, isouter=True)
        .where(Agent.id == agent_id)
    )
    if not include_archived:
        stmt = stmt.where(Agent.deleted_at.is_(None))
    if not include_tenant_assistant:
        stmt = stmt.where(Agent.is_tenant_assistant.is_(False))
    found = (await db.execute(stmt.execution_options(populate_existing=True))).one_or_none()
    if found is None:
        return None
    row: Agent = found[0]
    kind: str | None = found[1]
    owner_member_id: uuid.UUID | None = found[2]
    if row.department_id in scope.viewable:
        return row
    if kind == DEPARTMENT_KIND_PERSONAL:
        reachable = personal_reachable(
            owner_member_id=owner_member_id, member_id=member_id, manage_all=manage_all
        )
        return row if reachable else None
    if tenant_wide:
        return row
    return None


async def agents_whose_work_is_visible(
    db: AsyncSession,
    *,
    viewable: Collection[uuid.UUID],
    tenant_wide: bool,
    member_id: uuid.UUID | None,
    agent_ids: Collection[uuid.UUID],
) -> frozenset[uuid.UUID]:
    """Of `agent_ids`, the agents whose WORK this caller may read -- what a
    flow run's agent stage produced: its result, its table, its errors. One
    query however many agents.

    `visible_agent`'s rule as a batch, with the content term for a personal
    department: only its owner (`departments.repo.is_private_to`), never a
    tenant-wide reader or a `department:manage` holder, who may see such an
    agent's metadata and nothing it did. Otherwise an agent in one of the
    caller's `viewable` departments, or any agent under tenant-wide
    `agent:view` (`tenant_wide`, resolved by the caller with
    `tenant_wide_read`). An agent id with no row is visible to nobody: it
    may have been a personal agent, and only its row could say so."""
    if not agent_ids:
        return frozenset()
    rows = await db.execute(
        select(Agent.id, Agent.department_id, Department.kind, Department.owner_member_id)
        .join(Department, Department.id == Agent.department_id, isouter=True)
        .where(one_of(Agent.id, agent_ids))
    )
    seen: set[uuid.UUID] = set()
    for agent_id, department_id, kind, owner_member_id in rows:
        if kind == DEPARTMENT_KIND_PERSONAL:
            # Personal content is its owner's alone: not even an org admin.
            visible = member_id is not None and owner_member_id == member_id
        else:
            visible = tenant_wide or department_id in viewable
        if visible:
            seen.add(agent_id)
    return frozenset(seen)


# ------------------------------------------------------------ agent templates


@dataclass(frozen=True)
class TemplateSource:
    """An agent a person may start a new one from (`agents.template_catalog`).

    `shared` marks one reached ONLY because its owner shared it as a template
    (`Agent.shared_as_template`): the caller may not see it otherwise, so it
    may be shown through catalog fields alone and never as the agent itself."""

    agent: Agent
    shared: bool
    #: None for somebody else's personal department: its name is theirs.
    department_name: str | None
    personal: bool
    owner_member_id: uuid.UUID | None


def _shared_template_clause(tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """A shared agent that can be copied (`agents.hire_copy.is_copyable`):
    live, published, not awaiting its hire approval, never the Assistant."""
    return and_(
        Agent.tenant_id == tenant_id,
        Agent.shared_as_template.is_(True),
        Agent.deleted_at.is_(None),
        Agent.current_version_id.is_not(None),
        Agent.status != "pending_approval",
        Agent.is_tenant_assistant.is_(False),
    )


async def template_sources(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    scope: DepartmentScope,
    tenant_wide: bool,
    member_id: uuid.UUID,
) -> list[TemplateSource]:
    """What the template catalog lists as agents: every agent `visible_agents`
    shows this caller, then every agent shared as a template that it does not
    -- in the same tenant, copyable, never the Assistant. Three statements.

    The second group is the one read in this module that returns agents the
    caller cannot see; `shared` says so on each, and the catalog exposes only
    their catalog fields (name, role, summary, avatar seed, who shared it)."""
    visible, _total = await visible_agents(db, scope=scope, tenant_wide=tenant_wide)
    seen = {a.id for a in visible}
    shared_stmt = (
        select(Agent).where(_shared_template_clause(tenant_id)).order_by(Agent.created_at, Agent.id)
    )
    if seen:
        shared_stmt = shared_stmt.where(Agent.id.not_in(seen))
    shared = list((await db.execute(shared_stmt)).scalars())
    department_ids = {a.department_id for a in (*visible, *shared)}
    departments: dict[uuid.UUID, tuple[str, str, uuid.UUID | None]] = {}
    if department_ids:
        rows = await db.execute(
            select(
                Department.id, Department.name, Department.kind, Department.owner_member_id
            ).where(Department.id.in_(department_ids))
        )
        departments = {row[0]: (row[1], row[2], row[3]) for row in rows.tuples()}
    out: list[TemplateSource] = []
    for agent, is_shared in [*((a, False) for a in visible), *((a, True) for a in shared)]:
        name, kind, owner = departments.get(agent.department_id, (None, None, None))
        personal = kind == DEPARTMENT_KIND_PERSONAL
        out.append(
            TemplateSource(
                agent=agent,
                shared=is_shared,
                department_name=None if personal and owner != member_id else name,
                personal=personal,
                owner_member_id=owner if personal else None,
            )
        )
    return out


async def template_source(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    scope: DepartmentScope,
    tenant_wide: bool,
    member_id: uuid.UUID,
    agent_id: uuid.UUID,
) -> Agent | None:
    """The agent a hire of a copy starts from, or None for "no such agent"
    and "not yours to copy" alike (the caller 404s on both): one this caller
    sees (`visible_agent`, archived included, so the caller can say it cannot
    be copied), or one shared as a template that can be copied. A shared one
    that is archived, unpublished or unshared since is not found -- its
    owner took it back."""
    found = await visible_agent(
        db,
        scope=scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=member_id,
        include_archived=True,
    )
    if found is not None:
        return found
    stmt = select(Agent).where(Agent.id == agent_id, _shared_template_clause(tenant_id))
    return (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()


# ------------------------------------------------------------------ run reach


@dataclass(frozen=True)
class RunReach:
    """Whose runs one caller may reach: every agent's, or those of the agents
    in `departments`.

    A run carries no department of its own; it is visible exactly when its
    AGENT is. So a run read is an agent read with one more question asked --
    does this caller hold the run permission there -- and it is answered by
    the same `scope.viewable` term `visible_agent(s)` reads, rather than by a
    second notion of "may see this run" that could disagree with
    `GET /agents/{id}`. Built only by `run_reach` below.
    """

    every_agent: bool
    departments: frozenset[uuid.UUID]
    #: The personal departments private to this caller
    #: (`departments.repo.is_private_to`): every one but those the caller
    #: owns. Taken out of BOTH branches -- `every_agent` included -- by
    #: `restrict_to_run_reach` and `run_reachable_agent`, because no
    #: tenant-wide grant reads what a personal agent did (spec A4). Required,
    #: never defaulted: a reach built without asking is a reach that forgot.
    #: Empty only on the emergency-stop reach (`cancel_reach`, ruling U1).
    private: frozenset[uuid.UUID]
    #: Only on a START reach (`start_reach`): the personal departments whose
    #: agents this caller may not start -- every one but the caller's own,
    #: since only the owner acts on a personal agent. The same set as
    #: `private`; kept apart so `agent_runnable_in` can refuse a reach that
    #: was not built to start. None on a reach built to read or control runs.
    personal_refused: frozenset[uuid.UUID] | None = None
    #: The subject of the person reading. Of the tenant Assistant's runs a
    #: reach admits only this member's own (`copilot.privacy`), whatever else
    #: it admits; None admits none of them.
    reader: uuid.UUID | None = None
    #: Only on the emergency-stop reach (`cancel_reach`): every member's
    #: Assistant run may be stopped. Its route answers without content.
    every_conversation: bool = False


#: The permissions a run door asks for. None of them is a seat permission, and
#: `run_reach` relies on that: a caller who holds one holds it TENANT-WIDE
#: (`authority.tenant_wide`), and the departmental narrowing is then the agent
#: term alone (`scope.viewable`). If one of these ever joined `SEAT_PERMISSIONS`,
#: a seat could carry it in fewer departments than the caller sees agents in,
#: and `scope.viewable` would be the wrong set -- so that is refused at import,
#: where the commit making it fails CI rather than widening a read.
RUN_PERMISSIONS: frozenset[str] = frozenset({perm(RUN, VIEW), RUN_START, RUN_CONTROL})
if RUN_PERMISSIONS & DEPARTMENT_SCOPABLE:  # pragma: no cover - import-time guard
    raise RuntimeError(
        f"{sorted(RUN_PERMISSIONS & DEPARTMENT_SCOPABLE)} became seat permissions; "
        "agents.repo.run_reach narrows by scope.viewable and must learn the seat's "
        "own department set first"
    )


def reads_every_run(authority: Authority, permission: str) -> bool:
    """Whether this caller reaches EVERY agent's runs with `permission`: a
    tenant-wide read (`tenant_wide_read`) of both `agent:view` and `permission`.

    The one definition of "company-wide run reader" -- `run_reach` uses it, and
    so does the realtime socket, which has no scope and can only admit
    every-agent readers to a tenant-wide fan-out.
    """
    if permission not in RUN_PERMISSIONS:
        raise ValueError(f"{permission!r} is not a run permission")
    return tenant_wide_read(authority, perm(AGENT, VIEW)) and tenant_wide_read(
        authority, permission
    )


def _base_reach(*, authority: Authority, scope: DepartmentScope, permission: str) -> RunReach:
    """`run_reach` before the private departments are taken out (`private`
    empty). Only `run_reach` and `cancel_reach` build on it."""
    if reads_every_run(authority, permission):
        return RunReach(
            every_agent=True,
            departments=frozenset(),
            private=frozenset(),
            reader=scope.member_id,
        )
    held = permission in authority.tenant_wide
    departments = scope.viewable if held else frozenset()
    return RunReach(
        every_agent=False,
        departments=departments | scope.owner_departments_for(permission),
        private=frozenset(),
        reader=scope.member_id,
    )


async def run_reach(
    db: AsyncSession, *, authority: Authority, scope: DepartmentScope, permission: str
) -> RunReach:
    """Whose runs this caller may reach with `permission`.

    Every agent's (`reads_every_run`): including those of deleted agents --
    but never a personal department's the caller does not own (`private`), and
    of the tenant Assistant's only the caller's own (`reader`).

    Departmental: the caller holds `permission` (always tenant-wide, see
    `RUN_PERMISSIONS`) but does not read agents tenant-wide -- a composed role,
    which never widens past its seats. Such a caller reaches the runs of agents
    in `scope.viewable`, the departments where `visible_agent` shows them the
    agent; deleted agents included (their history stays readable to whoever
    may see their department), the tenant Assistant never (`visible_agent`
    never shows it to a departmental caller either).

    The owner's seat: a personal department's owner reaches their own agents'
    runs with any run permission (`PERSONAL_OWNER_PERMISSIONS`) whether or not
    their role holds it -- added to the departmental set, never widening it
    past `scope.personal_owned`.

    Private (spec A4, `departments.repo.is_private_to`): one query for the
    tenant's personal departments the caller does not own, taken out of
    either branch by every reader of this reach.

    Neither: nothing. Same fail-closed shape as `visible_agents`' early return.
    """
    base = _base_reach(authority=authority, scope=scope, permission=permission)
    private = frozenset((await db.execute(private_department_ids(scope))).scalars())
    return replace(base, private=private)


def cancel_reach(*, authority: Authority, scope: DepartmentScope) -> RunReach:
    """The `run:control` reach of the emergency stop (ruling U1): `run_reach`
    WITHOUT the private departments and with every member's Assistant runs, so
    an admin may still cancel a runaway run of either. Only `POST
    /runs/{id}/cancel` builds it, and that route answers a private run with no
    content and audits who stopped it. Never a reach to read from."""
    base = _base_reach(authority=authority, scope=scope, permission=RUN_CONTROL)
    return replace(base, every_conversation=True)


async def start_reach(
    db: AsyncSession,
    *,
    authority: Authority,
    scope: DepartmentScope,
) -> RunReach:
    """`run_reach` for `run:start`, plus the personal departments this caller
    may not start agents in (`RunReach.personal_refused`) -- the private ones,
    since only the owner acts on a personal agent. The only reach
    `agent_runnable_in` answers from. Tenant-scoped by RLS, as
    `private_department_ids` is."""
    base = await run_reach(db, authority=authority, scope=scope, permission=RUN_START)
    return replace(base, personal_refused=base.private)


def in_start_reach(reach: RunReach, agent: Agent) -> bool:
    """Whether `agent` lies inside the caller's `run:start` reach, whatever its
    state: never a personal agent the caller does not own, otherwise every
    agent or those of `reach.departments`. The run route asks this alone to
    tell "not yours" (404) from "awaiting hire approval" (409)."""
    if reach.personal_refused is None:
        raise ValueError("a start question needs a start reach (agents.repo.start_reach)")
    if agent.department_id in reach.personal_refused:
        return False
    if reach.every_agent:
        return True
    return agent.department_id in reach.departments and not agent.is_tenant_assistant


def agent_runnable_in(reach: RunReach, agent: Agent | None) -> bool:
    """What `POST /agents/{agent_id}/run` admits (`api/v1/run.py`): a live agent
    not awaiting hire approval, inside the caller's `run:start` reach -- which
    never holds a personal agent of somebody else (only the owner acts on one).

    The one answer to "may this caller start this agent" for code that already
    holds a start reach (`start_reach`) -- the run route, the boards listing's
    `may_run`, and the Copilot's roster, delegation and agent match
    (`copilot/agent_match.py`) all ask it, so none can drift from the others.
    """
    if reach.personal_refused is None:
        raise ValueError("a start question needs a start reach (agents.repo.start_reach)")
    if agent is None or agent.deleted_at is not None or agent.status == "pending_approval":
        return False
    return in_start_reach(reach, agent)


def runnable_agent_clause(reach: RunReach) -> ColumnElement[bool]:
    """`agent_runnable_in` as an `Agent` predicate, for a listing that must
    cut its page in SQL: the same terms in the same meaning. Keep the two in
    step; `test_startable_agents_sql_matches_the_start_rules` compares them."""
    if reach.personal_refused is None:
        raise ValueError("a start question needs a start reach (agents.repo.start_reach)")
    terms: list[ColumnElement[bool]] = [
        Agent.deleted_at.is_(None),
        Agent.status != "pending_approval",
    ]
    if reach.personal_refused:
        terms.append(Agent.department_id.not_in(reach.personal_refused))
    if not reach.every_agent:
        if not reach.departments:
            return false()
        terms += [
            Agent.department_id.in_(reach.departments),
            Agent.is_tenant_assistant.is_(False),
        ]
    return and_(*terms)


async def startable_agents(
    db: AsyncSession, *, reach: RunReach, tenant_id: uuid.UUID
) -> list[tuple[Agent, str]]:
    """Every agent `POST /agents/{agent_id}/run` would start for the caller, with the name
    of its department, by name. Without Oscar, whom one asks in a chat."""
    rows = await db.execute(
        select(Agent, func.coalesce(Department.name, ""))
        .outerjoin(Department, Department.id == Agent.department_id)
        .where(
            Agent.tenant_id == tenant_id,
            Agent.is_tenant_assistant.is_(False),
            runnable_agent_clause(reach),
        )
        .order_by(func.lower(Agent.name), Agent.name, Agent.id)
    )
    return list(rows.tuples())


async def resolve_run_reach(
    request: Request, db: AsyncSession, actor: HumanActor, permission: str
) -> RunReach:
    """`run_reach` for an HTTP caller, with the request-memoised authority."""
    authority = await authority_for_principal(request, db, actor.principal)
    return await run_reach(db, authority=authority, scope=actor.scope, permission=permission)


async def resolve_cancel_reach(request: Request, db: AsyncSession, actor: HumanActor) -> RunReach:
    """`cancel_reach` for an HTTP caller, with the request-memoised authority."""
    authority = await authority_for_principal(request, db, actor.principal)
    return cancel_reach(authority=authority, scope=actor.scope)


async def resolve_start_reach(request: Request, db: AsyncSession, actor: HumanActor) -> RunReach:
    """`start_reach` for an HTTP caller, with the request-memoised authority."""
    authority = await authority_for_principal(request, db, actor.principal)
    return await start_reach(db, authority=authority, scope=actor.scope)


def own_conversations(reach: RunReach) -> ColumnElement[bool]:
    """The queried `AgentRun` is no colleague's run with the tenant Assistant.
    `run_reachable_agent` admits an AGENT; a listing of that agent's runs or
    their files needs this too."""
    if reach.every_conversation:
        return true()
    return not_(others_oscar_run(reach.reader))


def restrict_runs_to_reach[TP: tuple[Any, ...]](stmt: Select[TP], reach: RunReach) -> Select[TP]:
    """`stmt` over `AgentRun`, narrowed to the runs `reach` admits: of the
    agents it admits, and never a colleague's conversation."""
    return _restrict_to_agents(stmt, AgentRun.agent_id, reach).where(own_conversations(reach))


def restrict_to_run_reach[TP: tuple[Any, ...]](
    stmt: Select[TP], agent_id: Any, reach: RunReach
) -> Select[TP]:
    """`stmt`, narrowed to rows whose `agent_id` column names an agent whose
    runs `reach` admits -- in the SAME statement, so a page size, an offset
    and a count stay true. Never a Python filter over a page already cut.

    Every-agent callers get no join, so a row naming an agent that no longer
    exists, or none at all, stays theirs as before; only rows naming an agent
    of a private department (`reach.private`) are taken out, by a NOT IN over
    those agents' ids. A departmental caller is inner-joined to `Agent`: such
    a row is not shown, nor one of a private department. An empty department
    set short-circuits to `WHERE false`, never to a skipped filter -- the
    `IN ()` trap `visible_agents` documents.

    For rows that name an agent and no run (the activity feed). None of them
    says which member's conversation it is from, so the tenant Assistant's are
    shown to nobody. Rows that ARE runs go through `restrict_runs_to_reach`.
    """
    stmt = _restrict_to_agents(stmt, agent_id, reach)
    return stmt.where(or_(agent_id.is_(None), agent_id.not_in(oscar_agent_ids())))


def _restrict_to_agents[TP: tuple[Any, ...]](
    stmt: Select[TP], agent_id: Any, reach: RunReach
) -> Select[TP]:
    if reach.every_agent:
        if not reach.private:
            return stmt
        private_agents = select(Agent.id).where(Agent.department_id.in_(reach.private))
        return stmt.where(or_(agent_id.is_(None), agent_id.not_in(private_agents)))
    return stmt.join(Agent, Agent.id == agent_id).where(_departmental_agent(reach))


def _departmental_agent(reach: RunReach) -> ColumnElement[bool]:
    """The `Agent` predicate for a caller who is not every-agent."""
    departments = reach.departments - reach.private
    if not departments:
        return false()
    return and_(
        Agent.department_id.in_(departments),
        Agent.is_tenant_assistant.is_(False),
    )


async def run_reachable_agent(
    db: AsyncSession, *, reach: RunReach, tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> Agent | None:
    """One agent whose runs `reach` admits, or `None` for both "no such row"
    and "exists outside reach" -- the caller 404s on either, as
    `visible_agent` does; an agent of a private department (`reach.private`)
    is outside every reach but `cancel_reach`. Deleted agents are included;
    the run routes that must refuse one (starting a run) check `deleted_at`
    themselves.
    """
    # The tenant is written out as well as left to RLS, as every run route does.
    stmt = _in_run_reach(
        select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tenant_id), reach
    )
    return (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()


async def run_reachable_agent_ids(
    db: AsyncSession, *, reach: RunReach, tenant_id: uuid.UUID, agent_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of `agent_ids` `run_reachable_agent` admits, in ONE query."""
    if not agent_ids:
        return set()
    stmt = _in_run_reach(
        select(Agent.id).where(one_of(Agent.id, agent_ids), Agent.tenant_id == tenant_id), reach
    )
    return set((await db.execute(stmt)).scalars())


def _in_run_reach[TP: tuple[Any, ...]](stmt: Select[TP], reach: RunReach) -> Select[TP]:
    """`stmt` over `Agent`, narrowed to the agents whose runs `reach` admits."""
    if not reach.every_agent:
        return stmt.where(_departmental_agent(reach))
    if reach.private:
        return stmt.where(Agent.department_id.not_in(reach.private))
    return stmt
