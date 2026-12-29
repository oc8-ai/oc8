"""May the data a tool call touches reach whoever asked for it.

The one decision every tool gate takes. A wrong "allowed" shows somebody what
the source system hides from them, so whatever cannot be told is blocked.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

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
from oc8.data_rights.conversation import conversation_call
from oc8.data_rights.releases import (
    agent_in_review,
    live_member,
    release_for,
    team_departments,
)
from oc8.data_rights.touched import entries_in, note_areas, system_key
from oc8.db.savepoints import contained

if TYPE_CHECKING:
    from oc8.connections.access import ToolAccess

logger = logging.getLogger(__name__)

#: The `Decision.reason_code` of a call blocked here.
DATA_RIGHTS: Final = "data_rights"
#: The `connection_required` reason of a blocked call: a login the
#: organisation has does not answer it, only the person's own does.
OWN_LOGIN_NEEDED: Final = "own_login_needed"
#: The context key of a run with a call blocked here and no login to connect
#: for it. Not a `connection_required` without a system: that is cleared by the
#: system's name, and whoever reads one takes a connection to be missing.
ACCESS_REFUSED: Final = "access_refused"
_NO_ACCESS: Final = "You don't have access to this."
_REFUSAL: Final = _NO_ACCESS + " Connect your own login to {system}."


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

    departments: frozenset[uuid.UUID] = frozenset()
    if asker.kind == "person":
        member = await live_member(db, asker.member_id) if asker.member_id is not None else None
        if member is None or member.tenant_id != agent.tenant_id:
            asker = UNIDENTIFIED  # gone since the run began
        elif not own_account:
            departments = await team_departments(db, member)
    if asker.kind == "automatic" or (own_account and asker.kind != "unidentified"):
        return judge(asker, placed, own_account=own_account)  # whatever is released

    in_review = await agent_in_review(db, agent, now)
    released = await release_for(
        db,
        conn=conn,
        departments=departments,
        outside=asker.outside,
        areas=placed,
        agent=agent if in_review is not None else None,
    )
    return judge(asker, placed, released=released, in_review=bool(in_review))


def judge(
    asker: Asker,
    placed: frozenset[str] | None,
    *,
    own_account: bool = False,
    released: Literal["released", "agent_released"] | None = None,
    in_review: bool = False,
) -> DataVerdict:
    """Rules 2 to 8 of `decide_data`, on what it looked up: whether `asker`, a
    live person when it is one, may see the areas `placed` (None: a call
    nobody can place) of a data system. `released`: `releases.Released.covers`
    of them. For whoever shows many answers at once and reads the rows in one go."""
    areas = placed or frozenset()
    if own_account and asker.kind != "unidentified":
        return DataVerdict(True, "own_login", areas)
    if asker.kind == "automatic":
        return DataVerdict(True, "automatic", areas)
    if released is not None:
        return DataVerdict(True, released, areas)
    if in_review:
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


class LoginGone(PermissionError):
    """A login that is not stored any more. Whose it was, nobody can say: never take it for
    the organisation's."""


@dataclass(frozen=True)
class SessionLogin:
    """The login a session that is already open was started with (None: the
    connection's own settings). A login connected since does not change it.
    Made by `open_login`."""

    login: uuid.UUID | None
    #: The member it belonged to when the session was opened; None: the organisation's.
    #: Never looked up again: a login removed since would seem to be nobody's.
    owner: uuid.UUID | None
    #: The stored login behind it, also one the connection is pinned to. None: there is none.
    stored: uuid.UUID | None


@dataclass(frozen=True)
class Reader:
    """Whom a call is judged for, when it finds a result stored earlier.
    Without anything known it reads nothing."""

    #: The login the call would run on (`login_key`).
    account: uuid.UUID | None = None
    #: Nobody asked: a schedule's work, or a call without a run. It may also
    #: read a result whose login nobody recorded.
    automatic: bool = False

    def may_read(self, account: uuid.UUID | None) -> bool:
        """Whether a result made with `account` (None: not known) is theirs."""
        return self.automatic if account is None else account == self.account


def login_key(conn: m.McpConnection, login: uuid.UUID | None) -> uuid.UUID:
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
    that had nothing to judge, or that nobody asked for, did not ask for the
    login; it is resolved here."""
    from oc8.connections.access import ConnectionRequired, resolve_tool_access

    if check.reads_data and check.asker.kind != "automatic":
        return Reader(login_key(conn, check.login))
    if check.refusal is not None or not check.may_answer:
        return Reader()
    automatic = False
    try:
        async with contained(db):
            asker = await resolve_asker(db, run)
            automatic = asker.kind == "automatic"
            if session is not None:
                return Reader(login_key(conn, session.login), automatic)
            access = await resolve_tool_access(
                db, run=run, agent=agent, conn=conn, tool=tool, asker=asker
            )
            found = access.oauth_connection or access.credential
            return Reader(login_key(conn, found.id if found is not None else None), automatic)
    except ConnectionRequired:
        return Reader(automatic=automatic)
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
    #: The member on whose own login the call reads, so that only they are known
    #: to be allowed to see it. None for an area released to the asker, whatever
    #: login it is read on.
    login_owner: uuid.UUID | None = None
    #: The login is some member's own, also where `login_owner` names nobody.
    members_login: bool = False
    #: Allowed only as part of the conversation that started the run: an answer
    #: into it, or a read of the message itself.
    conversation: Literal["reply", "read"] | None = None
    #: The call is blocked because nobody could judge it (an error, a login gone
    #: in between), not because access is missing: the next one may go through.
    unjudged: bool = False

    @property
    def may_answer(self) -> bool:
        """Whether the call may be answered at all, a stored result included."""
        return not self.no_login

    def covers(self, login: uuid.UUID | None) -> bool:
        """Whether the check still holds for a session on `login`, resolved
        after it. A person may disconnect or connect a login in between."""
        return self.may_answer and (not self.own_account or login == self.login)


def no_connection() -> DataCheck:
    """The check of a call on a connected system when its connection cannot be
    found: nobody can say what the call would reach, so it may not."""
    return DataCheck(refusal=no_access_text(), unjudged=True)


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
        async with contained(db):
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
        return DataCheck(refusal=no_access_text(), unjudged=True)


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

    if session is not None and not await still_stored(db, session):
        return DataCheck(refusal=no_access_text(), unjudged=True)
    if conn.tenant_id == agent.tenant_id and (
        not is_data_system(conn) or _placed(conn, tool, arguments) == frozenset()
    ):
        return DataCheck()
    asker = await resolve_asker(db, run)
    login: uuid.UUID | None = None
    owner: uuid.UUID | None = None
    if session is None:
        try:
            access = await resolve_tool_access(
                db, run=run, agent=agent, conn=conn, tool=tool, right=right, asker=asker
            )
            login, owner = await login_behind(db, conn, access)
        except ConnectionRequired:
            # The call fails for want of a login and says which.
            if asker.kind != "automatic":
                return DataCheck(asker=asker, no_login=True)
    else:
        login, owner = session.login, session.owner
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
        return DataCheck(
            None,
            verdict.areas,
            asker,
            own_account,
            reads_data=True,
            login=login,
            login_owner=None if verdict.reason in ("released", "agent_released") else owner,
            members_login=owner is not None,
        )
    within = conversation_call(
        run,
        asker=asker,
        conn=conn,
        login=login_key(conn, login),
        tool=tool,
        arguments=arguments,
    )
    if within is not None:
        # `reads_data` stays set for an answer too: what a rule wants to look
        # up for it is judged on its own (`lookups_allowed`).
        return DataCheck(
            None,
            verdict.areas,
            asker,
            own_account,
            reads_data=True,
            login=login,
            login_owner=owner,
            conversation=within,
        )
    refusal = no_access_text(conn, asker)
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


async def login_behind(
    db: AsyncSession, conn: m.McpConnection, access: ToolAccess
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The login a call with `access` runs on (None: the connection's own), and
    the member it belongs to (None: the organisation's). Raises `LoginGone`."""
    found = access.oauth_connection or access.credential
    if found is not None:
        return found.id, found.owner_member_id
    return None, await login_owner(db, _pinned_login(conn))


async def open_login(
    db: AsyncSession, conn: m.McpConnection, login: uuid.UUID | None
) -> SessionLogin:
    """What to keep of the `login` a session on `conn` is opened with. Raises `LoginGone`."""
    stored = login or _pinned_login(conn)
    return SessionLogin(login, await login_owner(db, stored), stored)


async def still_stored(db: AsyncSession, session: SessionLogin) -> bool:
    """Whether the login of an open session is there still. One that was removed ends the
    use of the session, though the system may go on answering it."""
    try:
        return await login_owner(db, session.stored) == session.owner
    except LoginGone:
        return False


async def login_owner(db: AsyncSession, login: uuid.UUID | None) -> uuid.UUID | None:
    """The member the login or sign-in belongs to; None: the organisation's, or
    no stored login at all. Raises `LoginGone` when it was removed."""
    if login is None:
        return None
    found = (
        await db.execute(
            select(m.Credential.owner_member_id)
            .where(m.Credential.id == login)
            .union_all(
                select(m.OAuthConnection.owner_member_id).where(m.OAuthConnection.id == login)
            )
        )
    ).first()
    if found is None:
        raise LoginGone(_NO_ACCESS)
    owner: uuid.UUID | None = found[0]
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
        if check.refusal is not None and not check.unjudged:
            async with contained(db):
                await _show_refusal(db, run, conn, check.asker, ctx)
        # An answer tells the run nothing of the system it goes through.
        if check.refusal is None and check.reads_data and check.conversation != "reply":
            await note_areas(
                db,
                run,
                tool_key=system_key(conn),
                areas=check.areas,
                own_account=check.login_owner is not None,
                owner=check.login_owner,
                members_login=check.members_login,
                unasked=check.asker.unasked,
            )
    except Exception as exc:
        logger.warning("data rights note on %s failed: %s", conn.name, type(exc).__name__)
        refusal = check.refusal or no_access_text(conn, check.asker)
        return Decision(Effect.DENY, refusal, reason_code=DATA_RIGHTS)
    if check.refusal is None:
        return decision
    return Decision(Effect.DENY, check.refusal, reason_code=DATA_RIGHTS)


def entries_read(conn: m.McpConnection, check: DataCheck) -> frozenset[str] | None:
    """What `apply_check` notes of the checked call, for one thing it gave. None: it says
    of no entry that it was read, so nobody can tell who may see it."""
    if check.refusal is not None or check.no_login or check.conversation is not None:
        return None
    if check.reads_data:
        return entries_in(system_key(conn), check.areas, check.login_owner)
    return None if is_data_system(conn) else frozenset()


def no_access_text(conn: m.McpConnection | None = None, asker: Asker | None = None) -> str:
    """What the model is told instead of a result. It never says whether
    there is anything to see. Only a person known to ask has a login to
    connect: what an agent is told, it may pass on to whoever wrote from
    outside, so everybody else learns neither that nor the system's name."""
    from oc8.connections.integrations import integration_for_connection

    if conn is None or asker is None or asker.kind != "person":
        return _NO_ACCESS
    integration = integration_for_connection(conn)
    return _REFUSAL.format(system=integration.label if integration else conn.name)


async def _show_refusal(
    db: AsyncSession,
    run: m.AgentRun,
    conn: m.McpConnection,
    asker: Asker,
    ctx: dict[str, Any] | None,
) -> None:
    """Show on the run that access is missing: to a person who asked, where to
    connect a login of their own, when the system is one they can connect. Else
    only that it is missing, not for what. A test run shows nobody."""
    from oc8.agent.rehearsal import is_rehearsal
    from oc8.connections.access import ConnectionRequired
    from oc8.connections.integrations import integration_for_connection
    from oc8.runtime.run_context import merge_context

    if is_rehearsal(run):
        return
    integration = integration_for_connection(conn) if asker.kind == "person" else None
    patch: dict[str, Any] = {ACCESS_REFUSED: True}
    if integration is not None:
        needed = ConnectionRequired(integration, OWN_LOGIN_NEEDED)
        patch = {"connection_required": needed.as_context()}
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
    if check.refusal is not None or not check.may_answer:
        return False
    if not check.reads_data or check.asker.kind == "automatic" or check.own_account:
        return True
    try:
        async with contained(db):
            # Of a call only the areas it touches are judged: once for all the
            # reads that touch the same ones.
            judged: set[frozenset[str] | None] = set()
            for tool, arguments in reads:
                placed = _placed(conn, tool, arguments)
                if placed in judged:
                    continue
                judged.add(placed)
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
