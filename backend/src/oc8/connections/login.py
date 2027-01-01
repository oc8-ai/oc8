"""Which tool login a call uses: one order for agents and the Copilot
(unified connections design, "Resolver order").

1. The own login of the person asking (`asker_with_own_login`), if they have
   one: the source system then decides what they see. Only an agent released
   to answer them about everything in the system keeps its explicit choice
   (step 2) first; one released for some areas would refuse the rest to
   somebody whose login may read it. Work nobody asked for skips this.
2. The agent's explicit choice (`AgentToolAccess`: a fixed login, or "the
   person's own"). A row pinned to a login (`McpConnection.credential_id`) is
   such a choice too, until it is consolidated.
3. The organisation login enabled for one of `department_ids`: one enabled
   for the department itself wins over one enabled for "all departments";
   exactly one of the winning tier -> it; several -> `ambiguous`.
4. An unconsolidated department row that still carries copied login values
   (complete or not) serves its department (`legacy`): a department's own
   account is never swapped for the organisation's single login.
5. Only when no login of the type is enabled for any department at all (a
   tenant that never used enablement): the organisation's single login;
   otherwise `not_configured`.

A sign-in (OAuth) integration takes steps 1 and 2, then the department's
app-only setup and user mode as before. Core-neutral: driven by the tool
pack's `credential_env_fields`, never by a vendor.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.access import (
    ConnectionRequired,
    _fixed,
    _require_schedule_confirmed,
    _trigger_owner_ok,
    _user,
    is_triggered,
    schedule_confirmed,
    single_organisation_credential,
)
from oc8.connections.acting import ACTING_PERSON_WITHHELD, ActingPerson, resolve_acting_person
from oc8.connections.blocked import Blocks, load_blocks
from oc8.connections.integrations import Integration
from oc8.credentials.enablement import (
    chosen_credentials,
    credentials_in_use,
    enabled_credentials,
)

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker

Source = Literal["agent", "own", "department", "organisation", "legacy"]


@dataclass(frozen=True)
class LoginChoice:
    credential: m.Credential | None
    source: Source
    legacy_conn: m.McpConnection | None
    #: A sign-in integration's chosen account (steps 1-2 or user mode).
    oauth_connection: m.OAuthConnection | None = None


#: Run sources a trigger starts, which lend a person's own login only on the
#: consent their trigger carries.
_TRIGGER_SOURCES: Final = frozenset({"cron", "event", "webhook"})
#: Run sources that may lend a person's own login where work begins, ...
_BEGINS: Final = frozenset({"manual", "chat", "flow", "batch"}) | _TRIGGER_SOURCES
#: ... and where a run goes on with the work of another one, which it names.
#: A source in neither set never lends one: a handoff, which somebody else
#: shapes and accepts, a rehearsal, and any source nobody has decided about.
_GOES_ON: Final = frozenset({"delegation", "decision"})


async def _consented(db: AsyncSession, run: m.AgentRun, member_id: uuid.UUID) -> bool:
    """Whether no trigger is behind `run`, or one of `member_id`'s that they
    confirmed for the agent as it is."""
    if not is_triggered(run):
        return run.source not in _TRIGGER_SOURCES
    return await _trigger_owner_ok(db, run, member_id) and await schedule_confirmed(db, run)


async def asker_with_own_login(
    db: AsyncSession, run: m.AgentRun | None, asker: Asker | None = None
) -> uuid.UUID | None:
    """The person asking whose own login `run` uses first, or None: nobody
    identified asks, their account was withheld, or the run's source, or that
    of the run the work began with, is not one that lends it (`_BEGINS`,
    `_GOES_ON`).

    A run that goes on with another one's work (a delegation, however many
    hops down, a wake-up, a decision carried out) lends it only while the run
    the work began with is at most a day old, and not at all when that run
    cannot be told. A delegation or a decision, and work a flow or a batch
    started, lends it only to an agent they could have started themselves
    (`member_may_run_agent`). The server-side chain is read, carried keys
    alone are never trusted. Where a trigger started the run or the work it
    goes on with (a follow-up too), it takes the consent every personal
    account needs there: their own trigger, confirmed for the agent as it is.
    `asker`: when the caller knows it."""
    if run is None or run.source not in _BEGINS | _GOES_ON:
        return None
    # Deferred: all of them reach modules that import this one.
    from oc8.connections.causal import (
        LIVE_ORIGIN_MAX_AGE,
        causal_root,
        has_causal_link,
        words_came_by_messenger,
    )
    from oc8.copilot.agent_match import member_may_run_agent
    from oc8.data_rights.asker import ASKER_KEY, resolve_asker
    from oc8.runtime.person import claimed_role, person_context

    ctx = person_context(run)
    if ctx.get(ACTING_PERSON_WITHHELD):
        return None
    asker = asker if asker is not None else await resolve_asker(db, run)
    if asker.kind != "person" or asker.member_id is None:
        return None
    if not await _consented(db, run, asker.member_id):
        return None
    started_with: uuid.UUID | None = None
    claim: str | None = None
    if has_causal_link(run, through_decisions=True):
        root = await causal_root(db, run, through_decisions=True)
        if root is None or root.created_at is None or root.source not in _BEGINS:
            return None
        if root.created_at < dt.datetime.now(dt.UTC) - LIVE_ORIGIN_MAX_AGE:
            return None
        if not await _consented(db, root, asker.member_id):
            return None
        if not await words_came_by_messenger(db, run):
            claim = await claimed_role(db, root, asker.member_id)
        if run.source not in _GOES_ON:
            started_with = root.agent_id  # it goes on with its own work
    elif run.source in _GOES_ON:
        return None  # it does not say whose work it goes on with
    elif ASKER_KEY not in ctx:
        return asker.member_id  # they started this very run
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return None
    if (
        agent.id == started_with
        or agent.is_tenant_assistant
        or await member_may_run_agent(
            db,
            member_id=asker.member_id,
            agent=agent,
            token_role=claim,
        )
    ):
        return asker.member_id
    return None


async def live_member_for(db: AsyncSession, run: m.AgentRun | None) -> uuid.UUID | None:
    """The person a run's answer goes back to: the asker of a chat turn, on
    the web or a messenger, or of a delegation from one, under the conditions
    of `asker_with_own_login`. Never for a follow-up, a wake-up, or work
    outside a conversation, whose answers other people may read."""
    if run is None or run.source not in ("chat", "delegation"):
        return None
    ctx = run.context if isinstance(run.context, dict) else {}
    if ctx.get("followup") or not ctx.get("chat_session_id"):
        return None
    if run.source == "chat" and ctx.get("parent_task_id"):
        return None
    return await asker_with_own_login(db, run)


async def _own_is_blocked(
    db: AsyncSession, integration: Integration, conn: m.McpConnection, blocks: Blocks | None
) -> bool:
    """Whether an own login would be refused in the system, by either rule: the one
    `own_login` asks and the one of the connection the call takes (`access.blocked_login`)."""
    blocks = blocks or await load_blocks(db, conn.tenant_id)
    return bool(blocks.of_integration(integration) or blocks.of(conn))


async def own_login(
    db: AsyncSession,
    integration: Integration,
    member_id: uuid.UUID,
    *,
    blocks: Blocks | None = None,
) -> LoginChoice | None:
    """The member's own newest login of the type (or active sign-in), if any. None as well
    while an administrator blocks the system for people's own logins. `blocks`: read already
    for this very check."""
    if blocks is None:
        member = m.OrgMember
        tenant_id = await db.scalar(select(member.tenant_id).where(member.id == member_id))
        if tenant_id is None:
            return None
        blocks = await load_blocks(db, tenant_id)
    if blocks.of_integration(integration):
        return None
    if integration.kind == "oauth":
        active = await db.scalar(
            select(m.OAuthConnection)
            .where(
                m.OAuthConnection.provider == integration.provider,
                m.OAuthConnection.owner_member_id == member_id,
                m.OAuthConnection.grant_type == "authorization_code",
                m.OAuthConnection.status == "active",
            )
            .order_by(m.OAuthConnection.created_at.desc())
            .limit(1)
        )
        return None if active is None else LoginChoice(None, "own", None, oauth_connection=active)
    cred = await db.scalar(
        select(m.Credential)
        .where(
            m.Credential.credential_type == integration.credential_type,
            m.Credential.owner_member_id == member_id,
        )
        .order_by(m.Credential.created_at.desc())
        .limit(1)
    )
    return None if cred is None else LoginChoice(cred, "own", None)


async def enabled_anywhere(db: AsyncSession, credential_type: str) -> bool:
    """Whether any organisation login of the type is enabled for a department."""
    return bool(await credentials_in_use(db, credential_type))


def _cfg(conn: m.McpConnection) -> dict[str, Any]:
    return conn.config if isinstance(conn.config, dict) else {}


def holds_copied_login(conn: m.McpConnection, integration: Integration) -> bool:
    """An unconsolidated department row: it belongs to a department, pins no
    login, and its env still holds a value the login type maps onto."""
    if conn.department_id is None or conn.credential_id is not None:
        return False
    cfg = _cfg(conn)
    env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
    secret_env = cfg.get("secret_env") if isinstance(cfg.get("secret_env"), dict) else {}
    return any(
        (env or {}).get(name) or (secret_env or {}).get(name)
        for name in integration.credential_env_fields
    )


def _app_only(conn: m.McpConnection, department_ids: Sequence[uuid.UUID]) -> bool:
    """A department's app-only sign-in setup on this row (OAuth)."""
    return (
        conn.department_id is not None
        and conn.department_id in department_ids
        and bool(_cfg(conn).get("oauth_connection_id"))
    )


async def _agent_choice(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    integration: Integration,
    conn: m.McpConnection,
    acting: ActingPerson,
) -> LoginChoice | None:
    row = await db.scalar(
        select(m.AgentToolAccess).where(
            m.AgentToolAccess.agent_id == agent.id, m.AgentToolAccess.tool_key == conn.name
        )
    )
    if row is None:
        if conn.credential_id is not None:
            # A row pinned to one login (`/mcp/logins`): the agent's choice,
            # until consolidation turns it into an access row.
            return LoginChoice(None, "legacy", conn)
        return None
    if row.mode == "fixed":
        access = await _fixed(db, row, agent, run, conn.name, integration, acting)
        return LoginChoice(
            access.credential, "agent", None, oauth_connection=access.oauth_connection
        )
    # mode "user": the acting person's own login, or connection required.
    return await _user_mode(db, run=run, integration=integration, acting=acting)


async def _user_mode(
    db: AsyncSession, *, run: m.AgentRun | None, integration: Integration, acting: ActingPerson
) -> LoginChoice:
    if run is not None and acting.member_id is not None:
        # Deferred: agent.rehearsal reaches the control tools, which import this.
        from oc8.agent.rehearsal import withholds_personal_accounts

        if await withholds_personal_accounts(db, run):
            # A rehearsal of a case someone else wrote: the starter's own
            # account is not lent to it (the call is simulated, wouldAsk
            # "account"). The plain "not connected" reason, so the model is
            # not told it is being tested.
            raise ConnectionRequired(integration, "not_connected")
        await _require_schedule_confirmed(db, run, integration, acting.member_id)
    access = await _user(db, integration, acting)
    return LoginChoice(access.credential, "own", None, oauth_connection=access.oauth_connection)


async def _released_to(
    db: AsyncSession, agent: m.Agent, conn: m.McpConnection, member_id: uuid.UUID
) -> bool:
    """Whether the agent is released to answer a team of the member about
    everything in this system, so it answers them with the login it was given."""
    # Deferred: the releases read the department and edition packages.
    from oc8.data_rights.releases import (
        ALL_AREAS,
        areas_through_agent,
        live_member,
        shares_name,
        team_departments,
    )

    member = await live_member(db, member_id)
    departments = await team_departments(db, member) if member is not None else frozenset()
    return (
        bool(departments)
        and ALL_AREAS
        in await areas_through_agent(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            department_ids=departments,
            tool_key=conn.name,
        )
        and not await shares_name(db, conn)
    )


async def resolve_login(
    db: AsyncSession,
    *,
    agent: m.Agent | None,
    integration: Integration,
    conn: m.McpConnection,
    live_member_id: uuid.UUID | None,
    department_ids: Sequence[uuid.UUID],
    right: Literal["read", "modify"],
    run: m.AgentRun | None = None,
    acting: ActingPerson | None = None,
    blocks: Blocks | None = None,
) -> LoginChoice:
    """The login a call through `conn` uses (module docstring for the order).

    `live_member_id`: the person whose own login comes first.
    `department_ids`: an agent's own department; for the Copilot, the
    person's departments whose frame grants `right` (empty: none lends a
    login, only the person's own may be used). `run`: the agent run, for the
    agent's explicit choice and its consent rules; None for a Copilot direct
    access call, which has no choice of its own (step 2 is skipped); `agent`
    may then be None. `blocks`: as for `own_login`."""
    own = (
        await own_login(db, integration, live_member_id, blocks=blocks)
        if live_member_id is not None
        else None
    )
    if run is not None:
        assert agent is not None
        if (
            own is not None
            and live_member_id is not None
            and not await _released_to(db, agent, conn, live_member_id)
        ):
            return own
        acting = acting if acting is not None else await resolve_acting_person(db, run)
        try:
            chosen = await _agent_choice(
                db, run=run, agent=agent, integration=integration, conn=conn, acting=acting
            )
        except ConnectionRequired as exc:
            if (
                exc.reason == "login_unusable"
                and integration.kind == "oauth"
                and live_member_id is not None
                and not await _own_is_blocked(db, integration, conn, blocks)
                and not await _released_to(db, agent, conn, live_member_id)
            ):
                # The account chosen for the agent is gone, but whoever asks can
                # connect their own, which comes first (step 1).
                raise ConnectionRequired(integration, "not_connected") from None
            raise
        if chosen is not None:
            return chosen
    if own is not None:
        return own
    if integration.kind == "oauth":
        if _app_only(conn, department_ids):
            return LoginChoice(None, "legacy", conn)
        # User mode: the acting person's own sign-in, or why there is none.
        person = acting if run is not None and acting is not None else ActingPerson(live_member_id)
        return await _user_mode(db, run=run, integration=integration, acting=person)
    assert integration.credential_type is not None
    if not department_ids:
        # No department of the person's lends a login for this right.
        raise ConnectionRequired(integration, "not_connected")
    if conn.credential_id is not None:
        # A pinned row reached without an agent's choice (a Copilot call).
        return LoginChoice(None, "legacy", conn)
    enabled = await chosen_credentials(
        db, credential_type=integration.credential_type, department_ids=list(department_ids)
    )
    if len(enabled) == 1:
        return LoginChoice(enabled[0], "department", None)
    if len(enabled) > 1:
        raise ConnectionRequired(integration, "ambiguous")
    if conn.department_id in department_ids and holds_copied_login(conn, integration):
        # The department's own copied login (complete or not) keeps serving
        # it until consolidation turns it into an enabled login: never
        # silently replaced by the organisation's single one.
        return LoginChoice(None, "legacy", conn)
    if not await enabled_anywhere(db, integration.credential_type):
        only = await single_organisation_credential(db, integration.credential_type)
        if only is not None:
            return LoginChoice(only, "organisation", None)
    raise ConnectionRequired(integration, "not_configured")


async def offer_problem(
    db: AsyncSession,
    *,
    integration: Integration,
    conn: m.McpConnection,
    department_ids: Sequence[uuid.UUID],
    live_member_id: uuid.UUID | None = None,
    agent: m.Agent | None = None,
) -> ConnectionRequired | None:
    """Why the tool may not be offered, or None when a login resolves (steps
    2-5 of the order, without an agent's explicit choice -- a caller that has
    one offers the tool anyway). One rule for every offer, so an offer is
    never accepted and then refused for want of a login. An incomplete login
    still resolves: the call names its missing fields
    (`runtime_env._require_complete`) instead of hiding the tool."""
    try:
        await resolve_login(
            db,
            agent=agent,
            integration=integration,
            conn=conn,
            live_member_id=live_member_id,
            department_ids=department_ids,
            right="read",
        )
    except ConnectionRequired as exc:
        return exc
    return None


async def login_chosen(
    db: AsyncSession,
    *,
    agent_id: uuid.UUID | None,
    department_id: uuid.UUID | None,
    tool_key: str,
    login_row: m.McpConnection | None = None,
) -> bool:
    """Whether a login tool needs no narrowing pin for this agent: it has an
    explicit access row (`AgentToolAccess`, what a login-pinned row became
    when consolidated), or an organisation login of the tool's type is
    enabled for its department. The legacy "set connection_id" rule only
    applies when neither is true."""
    from oc8.connections.integrations import (
        enabled_tool_pack_connection,
        integration_for_connection,
    )

    if agent_id is not None:
        found = await db.scalar(
            select(m.AgentToolAccess.id).where(
                m.AgentToolAccess.agent_id == agent_id, m.AgentToolAccess.tool_key == tool_key
            )
        )
        if found is not None:
            return True
    if department_id is None:
        return False
    template = await enabled_tool_pack_connection(db, tool_key)
    integration = template[2] if template is not None else None
    if integration is None and login_row is not None:
        integration = integration_for_connection(login_row)
    if integration is None or integration.credential_type is None:
        return False
    return bool(
        await enabled_credentials(
            db, credential_type=integration.credential_type, department_id=department_id
        )
    )
