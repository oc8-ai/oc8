"""May the data a tool call touches reach whoever asked for it.

The one decision every tool gate takes. A wrong "allowed" shows somebody what
the source system hides from them, so whatever cannot be told is blocked.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.pdp import Decision, Effect
from oc8.data_rights.areas import (
    call_areas,
    entity_area,
    is_data_system,
    resource_areas,
    unplaced_hint,
)
from oc8.data_rights.asker import UNIDENTIFIED, Asker, resolve_asker
from oc8.data_rights.releases import (
    ALL_AREAS,
    areas_of_departments,
    areas_through_agent,
    live_member,
    shares_name,
    team_departments,
)
from oc8.data_rights.touched import note_areas

logger = logging.getLogger(__name__)

#: The `Decision.reason_code` of a call blocked here.
DATA_RIGHTS: Final = "data_rights"
#: The `connection_required` reason of a blocked call: a login the
#: organisation has does not answer it, only the person's own does.
OWN_LOGIN_NEEDED: Final = "own_login_needed"
_REFUSAL: Final = "You don't have access to this. Connect your own login to {system}."


@dataclass(frozen=True)
class DataVerdict:
    allowed: bool
    reason: Literal[
        "own_login",
        "automatic",
        "released",
        "agent_released",
        "review",
        "no_data",
        "not_released",
        "unplaced",
        "unidentified",
    ]
    #: The areas the call touches; empty when it touches none or cannot be
    #: placed.
    areas: frozenset[str]


async def decide_data(
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    arguments: Mapping[str, Any],
    own_account: bool,
    now: datetime | None = None,
    areas: frozenset[str] | None = None,
) -> DataVerdict:
    """Whether `agent` may make this call for `asker`; the first rule that
    applies decides. A connection of another organisation is blocked first.

    `own_account`: the call runs on the asker's OWN login, so the source
    system decides what they see. An unidentified asker has none: a login the
    run may borrow, like a trigger creator's, is somebody else's. `areas`:
    judge these instead of the ones the call touches.

    1. no data system, or a call that returns no records: allowed
    2. the asker's own login: allowed
    3. automatic work: allowed, unplaced calls included; the agent's frame,
       narrowing and guardrails hold it
    4. areas released to a team department of the person cover the call
    5. the agent is released to one of those departments, or to the outside
       people it answers, for these areas or for everything it can reach.
       Neither 4 nor 5 holds for a name that more than one system has
    6. the agent existed before data rights and its review still runs:
       allowed, unplaced calls included; never the organisation's assistant
    7. a call that cannot be placed: blocked
    8. blocked
    """
    if conn.tenant_id != agent.tenant_id:
        return DataVerdict(False, "not_released", frozenset())
    if not is_data_system(conn):
        return DataVerdict(True, "no_data", frozenset())
    placed = areas or _placed(conn, tool, arguments)
    if placed is not None and not placed:
        return DataVerdict(True, "no_data", frozenset())
    areas = placed or frozenset()

    departments: frozenset[uuid.UUID] = frozenset()
    if asker.kind == "person":
        member = await live_member(db, asker.member_id) if asker.member_id is not None else None
        if member is None or member.tenant_id != agent.tenant_id:
            asker = UNIDENTIFIED  # gone since the run began
        elif not own_account:
            departments = await team_departments(db, member)
    if own_account and asker.kind != "unidentified":
        return DataVerdict(True, "own_login", areas)
    if asker.kind == "automatic":
        return DataVerdict(True, "automatic", areas)

    releases_apply = bool(asker.outside or departments) and not await shares_name(db, conn)
    if (
        releases_apply
        and placed is not None
        and placed
        <= await areas_of_departments(
            db, tenant_id=agent.tenant_id, department_ids=departments, tool_key=conn.name
        )
    ):
        return DataVerdict(True, "released", areas)

    # As stored now: a run holds its agent for as long as it works, and an
    # administrator may have ended the review or archived the agent since.
    live = (
        await db.execute(
            select(m.Agent.is_tenant_assistant, m.Agent.data_rights_review_until).where(
                m.Agent.id == agent.id,
                m.Agent.tenant_id == agent.tenant_id,
                m.Agent.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if live is not None and releases_apply:
        through = await areas_through_agent(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            department_ids=None if asker.outside else departments,
            tool_key=conn.name,
        )
        if ALL_AREAS in through or (placed is not None and placed <= through):
            return DataVerdict(True, "agent_released", areas)

    if (
        live is not None
        and not live.is_tenant_assistant
        and live.data_rights_review_until is not None
        and live.data_rights_review_until > (now or datetime.now(UTC))
    ):
        return DataVerdict(True, "review", areas)
    if placed is None:
        return DataVerdict(False, "unplaced", areas)
    return DataVerdict(False, "not_released" if asker.kind == "person" else "unidentified", areas)


def _placed(
    conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str] | None:
    # Deferred: the agent package imports this one.
    from oc8.agent.control_tools import READ_RESOURCE

    if tool == READ_RESOURCE.name:
        return resource_areas(conn)
    return call_areas(conn, tool, arguments)


@dataclass(frozen=True)
class SessionLogin:
    """The login a session that is already open was started with (None: the
    connection's own settings). A login connected since does not change it."""

    login: uuid.UUID | None


@dataclass(frozen=True)
class Reader:
    """Whom a call is judged for, when it finds a result stored earlier.
    Without anything known it reads nothing."""

    #: The login the call would run on (`account_of`).
    account: uuid.UUID | None = None
    #: Nobody asked: a schedule's work, or a call without a run.
    automatic: bool = False

    def may_read(self, account: uuid.UUID | None) -> bool:
        """Whether a result made with `account` (None: not known) is theirs."""
        return self.automatic or (account is not None and account == self.account)


def account_of(conn: m.McpConnection, login: uuid.UUID | None) -> uuid.UUID:
    """Which login a call on `conn` runs on, as an id to compare: `login`, or
    else the one the connection is pinned to, or the connection itself, whose
    settings hold it."""
    return login or _pinned_login(conn) or conn.id


async def stored_reader(
    db: AsyncSession,
    check: DataCheck,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    session: SessionLogin | None = None,
) -> Reader:
    """Who would read what an earlier call of the checked one left. A check
    that had nothing to judge did not ask for the login; it is resolved here."""
    from oc8.connections.access import ConnectionRequired, resolve_tool_access

    if check.reads_data:
        if check.asker.kind == "automatic":
            return Reader(automatic=True)
        return Reader(account_of(conn, check.login))
    if check.refusal is not None or check.no_login:
        return Reader()
    try:
        async with _contained(db):
            asker = await resolve_asker(db, run)
            if asker.kind == "automatic":
                return Reader(automatic=True)
            if session is not None:
                return Reader(account_of(conn, session.login))
            access = await resolve_tool_access(
                db, run=run, agent=agent, conn=conn, tool=tool, asker=asker
            )
            found = access.oauth_connection or access.credential
            return Reader(account_of(conn, found.id if found is not None else None))
    except ConnectionRequired:
        return Reader()
    except Exception as exc:
        logger.warning("login of %s not resolved: %s", conn.name, type(exc).__name__)
        return Reader()


@dataclass(frozen=True)
class DataCheck:
    """What `check_data` found, before the rest of the gate has decided."""

    #: What the model is told instead of a result; None: not blocked.
    refusal: str | None = None
    areas: frozenset[str] = frozenset()
    asker: Asker = UNIDENTIFIED
    own_account: bool = False
    #: The call reads data of a system under a login that resolves.
    reads_data: bool = False
    #: The person's own login the call was judged on.
    login: uuid.UUID | None = None
    #: No login resolved, so nothing was judged: the call must fail for want
    #: of one, and until then return nothing stored or read before.
    no_login: bool = False

    def covers(self, login: uuid.UUID | None) -> bool:
        """Whether the check still holds for a session on `login`, resolved
        after it. A person may disconnect or connect a login in between."""
        return not self.no_login and (not self.own_account or login == self.login)


async def guard_data(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    arguments: Mapping[str, Any],
    decision: Decision,
    session: SessionLogin | None = None,
    right: Literal["read", "modify"] | None = None,
    ctx: dict[str, Any] | None = None,
) -> Decision:
    """`decision`, or a denial when the call may not reach whoever asked. A
    gate that reads a record before it decides uses the two halves."""
    if decision.effect is Effect.DENY:
        return decision
    check = await check_data(
        db,
        run=run,
        agent=agent,
        conn=conn,
        tool=tool,
        arguments=arguments,
        session=session,
        right=right,
    )
    return await apply_check(db, run=run, conn=conn, decision=decision, check=check, ctx=ctx)


async def check_data(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    arguments: Mapping[str, Any],
    session: SessionLogin | None = None,
    right: Literal["read", "modify"] | None = None,
) -> DataCheck:
    """Whether the call may reach whoever asked, as stored now. Writes nothing.
    `arguments` are the ones that would be sent. `session`: the open session
    the call would use; without one the login is the one it would get. A
    failure blocks the call and leaves the transaction usable."""
    try:
        async with _contained(db):
            return await _check(
                db,
                run=run,
                agent=agent,
                conn=conn,
                tool=tool,
                arguments=arguments,
                session=session,
                right=right,
            )
    except Exception as exc:
        # The type only: a message may quote what the call asked for.
        logger.warning("data rights check on %s failed: %s", conn.name, type(exc).__name__)
        return DataCheck(refusal=no_access_text(conn))


@asynccontextmanager
async def _contained(db: AsyncSession) -> AsyncIterator[None]:
    """A savepoint, so that a failing statement leaves the run's transaction
    usable. On the connection: rolling back one of the session's would expire
    every object the caller holds."""
    await db.flush()
    async with (await db.connection()).begin_nested():
        yield


async def _check(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    arguments: Mapping[str, Any],
    session: SessionLogin | None,
    right: Literal["read", "modify"] | None,
) -> DataCheck:
    # Deferred: the connections package imports this one.
    from oc8.connections.access import ConnectionRequired, resolve_tool_access

    if conn.tenant_id == agent.tenant_id and (
        not is_data_system(conn) or _placed(conn, tool, arguments) == frozenset()
    ):
        return DataCheck()
    asker = await resolve_asker(db, run)
    own_account = False
    login: uuid.UUID | None = None
    if asker.kind != "automatic":
        if session is None:
            try:
                access = await resolve_tool_access(
                    db, run=run, agent=agent, conn=conn, tool=tool, right=right, asker=asker
                )
            except ConnectionRequired:
                # The call fails for want of a login and says which.
                return DataCheck(asker=asker, no_login=True)
            found = access.oauth_connection or access.credential
            login = found.id if found is not None else None
            owner = (
                found.owner_member_id if found is not None else await _login_owner(db, conn, None)
            )
        else:
            login = session.login
            owner = await _login_owner(db, conn, session.login)
        own_account = asker.kind == "person" and owner is not None and owner == asker.member_id
    verdict = await decide_data(
        db,
        asker=asker,
        agent=agent,
        conn=conn,
        tool=tool,
        arguments=arguments,
        own_account=own_account,
    )
    if verdict.allowed:
        return DataCheck(None, verdict.areas, asker, own_account, reads_data=True, login=login)
    refusal = no_access_text(conn)
    area = entity_area(conn, tool, arguments) if verdict.reason == "unplaced" else None
    if area is not None:
        # Whoever may see the entity is told how to ask for it. Nobody else
        # learns that the call named something oc8 knows.
        entity = await decide_data(
            db,
            asker=asker,
            agent=agent,
            conn=conn,
            tool=tool,
            arguments=arguments,
            own_account=own_account,
            areas=frozenset({area}),
        )
        hint = unplaced_hint(conn, tool, arguments) if entity.allowed else None
        refusal = f"{refusal} {hint}" if hint else refusal
    return DataCheck(refusal, verdict.areas, asker, own_account)


def _pinned_login(conn: m.McpConnection) -> uuid.UUID | None:
    from oc8.ids import uuid_or_none

    config = conn.config if isinstance(conn.config, dict) else {}
    return conn.credential_id or uuid_or_none(config.get("oauth_connection_id"))


async def _login_owner(
    db: AsyncSession, conn: m.McpConnection, login: uuid.UUID | None
) -> uuid.UUID | None:
    """The member a login or sign-in belongs to; None: the organisation's, or
    gone. `login` None: the one the connection is pinned to."""
    login = login or _pinned_login(conn)
    if login is None:
        return None
    owner: uuid.UUID | None = await db.scalar(
        select(m.Credential.owner_member_id)
        .where(m.Credential.id == login)
        .union_all(select(m.OAuthConnection.owner_member_id).where(m.OAuthConnection.id == login))
    )
    return owner


async def apply_check(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    conn: m.McpConnection,
    decision: Decision,
    check: DataCheck,
    ctx: dict[str, Any] | None = None,
) -> Decision:
    """The gate's `decision` with the check applied: a policy denial stands, a
    blocked call is denied, an allowed one has its areas noted on the run.
    `ctx`: a caller's copy of the run context that it writes back whole."""
    if decision.effect is Effect.DENY:
        return decision
    try:
        if check.refusal is not None and check.asker.kind == "person":
            async with _contained(db):
                await _offer_connect(db, run, conn, ctx)
        if check.refusal is None and check.reads_data:
            await note_areas(
                db, run, tool_key=conn.name, areas=check.areas, own_account=check.own_account
            )
    except Exception as exc:
        logger.warning("data rights note on %s failed: %s", conn.name, type(exc).__name__)
        refusal = check.refusal or no_access_text(conn)
        return Decision(Effect.DENY, refusal, reason_code=DATA_RIGHTS)
    if check.refusal is None:
        return decision
    return Decision(Effect.DENY, check.refusal, reason_code=DATA_RIGHTS)


def no_access_text(conn: m.McpConnection) -> str:
    """What the model is told instead of a result. It never says whether
    there is anything to see."""
    from oc8.connections.integrations import integration_for_connection

    integration = integration_for_connection(conn)
    return _REFUSAL.format(system=integration.label if integration else conn.name)


async def _offer_connect(
    db: AsyncSession, run: m.AgentRun, conn: m.McpConnection, ctx: dict[str, Any] | None
) -> None:
    """Show the person where to connect a login of their own, when the system
    is one they can connect. A test run asks nobody."""
    from oc8.agent.rehearsal import is_rehearsal
    from oc8.connections.access import ConnectionRequired
    from oc8.connections.integrations import integration_for_connection
    from oc8.runtime.run_context import merge_context

    integration = integration_for_connection(conn)
    if integration is None or is_rehearsal(run):
        return
    patch = {"connection_required": ConnectionRequired(integration, OWN_LOGIN_NEEDED).as_context()}
    await merge_context(db, run, patch)
    if ctx is not None:
        ctx.update(patch)


async def lookups_allowed(
    db: AsyncSession,
    check: DataCheck,
    *,
    agent: m.Agent,
    conn: m.McpConnection,
    reads: Iterable[tuple[str, Mapping[str, Any]]],
) -> bool:
    """Whether the reads a rule needs to judge the checked call may be made
    for the same person. Their answer decides whether the call is held, so it
    would tell what the record says."""
    if check.refusal is not None or check.no_login:
        return False
    if not check.reads_data or check.asker.kind == "automatic" or check.own_account:
        return True
    try:
        async with _contained(db):
            for tool, arguments in reads:
                verdict = await decide_data(
                    db,
                    asker=check.asker,
                    agent=agent,
                    conn=conn,
                    tool=tool,
                    arguments=arguments,
                    own_account=False,
                )
                if not verdict.allowed:
                    return False
    except Exception as exc:
        logger.warning("data rights check on %s failed: %s", conn.name, type(exc).__name__)
        return False
    return True
