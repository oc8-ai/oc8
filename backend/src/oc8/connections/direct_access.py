"""Copilot direct access, the runtime side (design §3-§6): which runs may use
it, the grants of a conversation, and the view the PEP decides each call
against. Core-neutral: names no system."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.stages.b_direct_access import (
    HOLDING_DEPARTMENT,
    NO_DIRECT_ACCESS,
    DirectAccessView,
    Door,
)
from oc8.audit import append_event
from oc8.authz.pdp import Decision, ToolPolicy
from oc8.chat.main import MAIN_SUGGEST_AGAIN_AFTER
from oc8.connections.acting import ACTING_PERSON_WITHHELD
from oc8.connections.blocked import Blocks, blocked_by, load_blocks
from oc8.connections.causal import rights_door
from oc8.connections.integrations import integration_for_connection
from oc8.connections.tool_connection import tool_connection
from oc8.connections.usable import (
    direct_connection,
    member_departments_for,
    own_connection,
    own_login_keys,
    tool_key_connected,
)
from oc8.copilot.door import chat_door
from oc8.copilot.tools import uuid_or_none
from oc8.db.lists import one_of
from oc8.models.direct_access import grant_counts
from oc8.runtime.person import FOR_MEMBER, person_context, wrote_the_turn

#: Successful direct actions after which the Copilot suggests an agent (§11).
SUGGEST_AGENT_AFTER: Final = 2

#: Appended (user role) when the conversation reaches the threshold.
DIRECT_ACTION_NUDGE: Final = (
    "[oc8] You have now acted directly twice in this conversation. Once, in one "
    "sentence, suggest an agent for this kind of work if it is a good fit. "
    "Set one up (enter_agent_mode, propose_agent) only if the person agrees."
)


@dataclass(frozen=True)
class DirectAccessRun:
    member_id: uuid.UUID
    session_id: uuid.UUID
    #: What a department lends is used in the web chat alone. The person's own login serves
    #: them by every door.
    door: Door

    @property
    def may_change(self) -> bool:
        """Whether a change may be asked for. Nobody is there to ask in a follow-up."""
        return self.door != "followup"


def direct_access_run(run: m.AgentRun | None, agent: m.Agent) -> DirectAccessRun | None:
    """The member a Copilot run acts for, or None.

    A live web turn the conversation's own member wrote: `chat/service` stamps
    `on_behalf_of` on exactly those (§2: only a live conversation with a present member
    holds a grant). Or their turn from a messenger, or their follow-up: those name them by id
    alone (`runtime.person.FOR_MEMBER`; the name that goes with it is for display). Never a
    delegated or triggered run, or one whose person was withheld."""
    if run is None or not agent.is_tenant_assistant:
        return None
    ctx = person_context(run)
    if ctx.get(ACTING_PERSON_WITHHELD) or ctx.get("trigger_id") or ctx.get("parent_task_id"):
        return None
    came_by = chat_door(run.source, ctx)
    follows_up = isinstance(ctx.get("followup"), dict)
    if came_by is None or follows_up != (came_by == "followup"):
        return None
    member_id = uuid_or_none(ctx.get("on_behalf_of" if came_by == "web" else FOR_MEMBER))
    session_id = uuid_or_none(ctx.get("chat_session_id"))
    if member_id is None or session_id is None:
        return None
    return DirectAccessRun(member_id=member_id, session_id=session_id, door=came_by)


async def own_chat_turn(db: AsyncSession, run: m.AgentRun | None) -> DirectAccessRun | None:
    """The member whose own chat turn this run answers, with their
    conversation -- for any agent, the Copilot included -- or None.

    The turn must be the member's own words at the composer
    (`runtime.person.written_by_its_member`), in a conversation of theirs:
    the writer, told by id, is the session's live member. Never a
    scheduled, triggered or delegated run, nor a follow-up or a messenger
    turn. A card such a turn raises for a decision only that person can make
    (a web host they reach, `web_hold`) is theirs alone."""
    from oc8.runtime.person import written_by_its_member

    if run is None or run.source != "chat":
        return None
    ctx = run.context if isinstance(run.context, dict) else {}
    if not written_by_its_member(ctx) or ctx.get("trigger_id") or ctx.get("parent_task_id"):
        return None
    session_id = uuid_or_none(ctx.get("chat_session_id"))
    if session_id is None:
        return None
    session = await db.get(m.ChatSession, session_id)
    if session is None or session.tenant_id != run.tenant_id:
        return None
    member = await db.get(m.OrgMember, session.member_id)
    if (
        member is None
        or member.deleted_at is not None
        or member.tenant_id != run.tenant_id
        or not wrote_the_turn(ctx, member.id)
    ):
        return None
    return DirectAccessRun(member_id=member.id, session_id=session.id, door="web")


#: The run whose approved call is being decided or made, and that call's system (`on_a_yes`).
_ON_A_YES: ContextVar[tuple[uuid.UUID, frozenset[str]] | None] = ContextVar(
    "direct_access_on_a_yes", default=None
)


@contextmanager
def on_a_yes(run: m.AgentRun | None, tool_keys: Collection[str]) -> Iterator[None]:
    """Within it, a grant of `run`'s conversation for one of `tool_keys` counts although it has
    ended by itself -- never one the person took back. A person's yes to a held call carries
    that one call; everything else about it is asked as ever. For that call alone, and for
    opening its system: only around loading the view and resolving the login."""
    if run is None or not tool_keys:
        yield
        return
    token = _ON_A_YES.set((run.id, frozenset(tool_keys)))
    try:
        yield
    finally:
        _ON_A_YES.reset(token)


def _carried_keys(run: m.AgentRun | None) -> frozenset[str]:
    carried = _ON_A_YES.get()
    return carried[1] if run is not None and carried and carried[0] == run.id else frozenset()


def _counts(also_ended: Collection[str]) -> ColumnElement[bool]:
    if not also_ended:
        return grant_counts()
    return or_(
        grant_counts(),
        and_(
            m.DirectAccessGrant.revoked_at.is_(None),
            one_of(m.DirectAccessGrant.tool_key, also_ended),
        ),
    )


async def was_taken_back(db: AsyncSession, *, session_id: uuid.UUID, tool_key: str) -> bool:
    """Whether the person took the conversation's access to `tool_key` back: there was one, and
    the last is revoked. One that ended by itself is not (allowing it again closes it, but
    then there is a newer one)."""
    revoked = list(
        await db.scalars(
            select(m.DirectAccessGrant.revoked_at).where(
                m.DirectAccessGrant.chat_session_id == session_id,
                m.DirectAccessGrant.tool_key == tool_key,
            )
        )
    )
    return bool(revoked) and None not in revoked


async def systems_with_a_yes(
    db: AsyncSession, connection_ids: Collection[uuid.UUID]
) -> frozenset[str]:
    """The tool keys of the connections a run still has an approved call to make on."""
    if not connection_ids:
        return frozenset()
    return frozenset(
        await db.scalars(
            select(m.McpConnection.name).where(one_of(m.McpConnection.id, connection_ids))
        )
    )


async def active_grants(
    db: AsyncSession, *, session_id: uuid.UUID, also_ended: Collection[str] = ()
) -> list[m.DirectAccessGrant]:
    """The conversation's grants that count now: not revoked, not ended."""
    return list(
        (
            await db.execute(
                select(m.DirectAccessGrant)
                .execution_options(populate_existing=True)
                .where(
                    m.DirectAccessGrant.chat_session_id == session_id,
                    _counts(also_ended),
                )
                .order_by(m.DirectAccessGrant.tool_key)
            )
        ).scalars()
    )


async def active_grant(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    tool_key: str,
    run: m.AgentRun | None = None,
) -> m.DirectAccessGrant | None:
    """`run`: whose login is asked for; see `on_a_yes`."""
    row: m.DirectAccessGrant | None = await db.scalar(
        select(m.DirectAccessGrant)
        .execution_options(populate_existing=True)
        .where(
            m.DirectAccessGrant.chat_session_id == session_id,
            m.DirectAccessGrant.tool_key == tool_key,
            _counts(_carried_keys(run)),
        )
    )
    return row


async def is_members_session(db: AsyncSession, direct: DirectAccessRun) -> bool:
    """Whether the conversation is the member's own."""
    session = await db.get(m.ChatSession, direct.session_id, populate_existing=True)
    return session is not None and session.member_id == direct.member_id


async def load_direct_access(
    db: AsyncSession, *, run: m.AgentRun | None, agent: m.Agent
) -> DirectAccessView:
    """Read fresh for every call: a grant revoked or ended, a lost seat, a login or a system
    disconnected or blocked since the last call is gone from this view. Never cache it
    for the run."""
    direct = direct_access_run(run, agent)
    if run is None or direct is None or not await is_members_session(db, direct):
        return NO_DIRECT_ACCESS
    if direct.door == "followup" and not await lends_own_logins(db, run):
        return DirectAccessView(direct.member_id, door=direct.door)
    policy = ToolPolicy(enabled=True, read=True, modify=direct.may_change)
    # A turn that is not stored yet is of the agent's organisation all the same.
    blocks = await load_blocks(db, agent.tenant_id)
    keys = await own_login_keys(db, member_id=direct.member_id, blocks=blocks)
    own = {key: policy for key in keys}
    lending = {
        key: tuple(await member_departments_for(db, member_id=direct.member_id, tool_key=key))
        for key in own
    }
    door = await rights_door(db, run)
    view = DirectAccessView(direct.member_id, own=own, lending=lending, door=door)
    return await _with_grants(db, view, direct, run, blocks) if direct.door == "web" else view


async def lends_own_logins(db: AsyncSession, run: m.AgentRun | None) -> bool:
    """Whether a follow-up may use its person's own logins: as every work a trigger starts,
    only while the agent is as they saw it when they planned it."""
    from oc8.connections.access import schedule_confirmed

    return run is not None and await schedule_confirmed(db, run)


async def _with_grants(
    db: AsyncSession,
    view: DirectAccessView,
    direct: DirectAccessRun,
    run: m.AgentRun | None,
    blocks: Blocks,
) -> DirectAccessView:
    """`view` with what the person allowed in this conversation."""
    granted: dict[str, tuple[tuple[uuid.UUID, ToolPolicy], ...]] = {}
    rows = await active_grants(db, session_id=direct.session_id)
    ended: set[str] = set()
    if carried := _carried_keys(run):
        counting = {row.id for row in rows}
        rows = await active_grants(db, session_id=direct.session_id, also_ended=carried)
        ended = {row.tool_key for row in rows if row.id not in counting}
    blocked = blocks.of_keys({row.tool_key for row in rows})
    for row in rows:
        if row.member_id != direct.member_id or row.tool_key in blocked:
            continue
        departments = await member_departments_for(
            db, member_id=direct.member_id, tool_key=row.tool_key
        )
        if departments and await tool_key_connected(
            db,
            tool_key=row.tool_key,
            department_ids=[d for d, _p in departments],
            member_id=direct.member_id,
        ):
            granted[row.tool_key] = tuple(departments)
    # A call on the person's own login needs no grant, so none of its has ended.
    lent = granted.keys() - view.own.keys()
    return replace(
        view,
        granted=granted,
        ended=frozenset(ended & lent),
        asks=frozenset() if view.door == "web" else frozenset(lent),
    )


async def direct_connections(
    db: AsyncSession, *, run: m.AgentRun | None, agent: m.Agent, right: str | None
) -> list[m.McpConnection]:
    """The rows a Copilot run opens: one per key it reaches. For the person's own login the
    system's shared one; else resolved for the person (§6) from a department granting
    `right`, never from the Copilot's own department.

    `right=None` opens each key with the STRONGEST right the person holds for
    it (R23): a row of a department granting modify -- one granting read too
    when there is one -- else a reading department's. A run opens one row per
    key, so it must be one both its reads and its writes may use."""
    view = await load_direct_access(db, run=run, agent=agent)
    if run is None:
        return []
    blocks = await load_blocks(db, run.tenant_id) if view.granted else None
    out: list[m.McpConnection] = []
    for key, policy in view.own.items():
        if right is not None and not policy.has_right(right):
            continue
        conn = await own_connection(db, tenant_id=run.tenant_id, tool_key=key)
        if conn is not None:
            out.append(conn)
    for key, departments in view.granted.items():
        if key in view.own:
            continue
        conn = (
            await direct_connection(
                db, tenant_id=run.tenant_id, tool_key=key, departments=departments, right=right
            )
            if right is not None
            else await _strongest_connection(
                db, tenant_id=run.tenant_id, tool_key=key, departments=departments
            )
        )
        # Another one of the name may be open, which is why the grant counts.
        if conn is not None and not await blocked_by(db, conn, blocks=blocks):
            out.append(conn)
    return out


async def _strongest_connection(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    tool_key: str,
    departments: tuple[tuple[uuid.UUID, ToolPolicy], ...],
) -> m.McpConnection | None:
    modifying = [(d, p) for d, p in departments if p.has_right("modify")]
    both = [(d, p) for d, p in modifying if p.has_right("read")]
    for candidates in (both, modifying):
        if not candidates:
            continue
        # Only a row that exists already: resolving for modify must never
        # materialise a fallback row while a reading department has one.
        connected = await tool_connection(
            db, name=tool_key, department_id=[d for d, _p in candidates]
        )
        if connected is not None:
            return await direct_connection(
                db,
                tenant_id=tenant_id,
                tool_key=tool_key,
                departments=candidates,
                right="modify",
            )
    return await direct_connection(
        db, tenant_id=tenant_id, tool_key=tool_key, departments=departments, right="read"
    )


async def note_direct_action(
    db: AsyncSession, *, run: m.AgentRun, tool_key: str, tool: str, succeeded: bool, own: bool
) -> bool:
    """Audit one call executed on behalf of the member. One through a grant (not
    on a login of their `own`, which needs none) is counted when it succeeded;
    say whether it is the one
    after which the Copilot suggests an agent: once per conversation, in the
    main one at most once in 30 days (`MAIN_SUGGEST_AGAIN_AFTER`)."""
    ctx = run.context or {}
    direct_session = uuid_or_none(ctx.get("chat_session_id"))
    # A messenger's turn and a follow-up name the member by id alone (`direct_access_run`).
    member = uuid_or_none(ctx.get("on_behalf_of")) or uuid_or_none(ctx.get(FOR_MEMBER))
    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="agent",
        actor_id=run.agent_id,
        category="copilot",
        action="direct_access.call",
        resource={
            "tool": tool,
            "connection": tool_key,
            "chat_session_id": str(direct_session) if direct_session else None,
            "on_behalf_of": str(member) if member else None,
            "run_id": str(run.id),
            "succeeded": succeeded,
        },
    )
    if own or not succeeded or direct_session is None:
        return False
    row = await active_grant(db, session_id=direct_session, tool_key=tool_key)
    if row is None:
        return False
    # Atomic in SQL: two concurrent direct actions must both count.
    await db.execute(
        update(m.DirectAccessGrant)
        .where(m.DirectAccessGrant.id == row.id)
        .values(actions=m.DirectAccessGrant.actions + 1)
    )
    await db.refresh(row)
    rows = (
        (
            await db.execute(
                select(m.DirectAccessGrant)
                .execution_options(populate_existing=True)
                .where(m.DirectAccessGrant.chat_session_id == direct_session)
            )
        )
        .scalars()
        .all()
    )
    now = dt.datetime.now(dt.UTC)
    last = max((r.agent_suggested_at for r in rows if r.agent_suggested_at), default=None)
    if last is not None:
        session = await db.get(m.ChatSession, direct_session)
        if session is None or not session.main or last > now - MAIN_SUGGEST_AGAIN_AFTER:
            return False
    if sum(r.actions for r in rows if last is None or r.granted_at > last) < SUGGEST_AGENT_AFTER:
        return False
    row.agent_suggested_at = now
    await db.flush()
    return True


async def revoke_grant(
    db: AsyncSession, *, grant: m.DirectAccessGrant, member_id: uuid.UUID
) -> None:
    if grant.revoked_at is not None:
        return
    grant.revoked_at = dt.datetime.now(dt.UTC)
    await db.flush()
    await append_event(
        db,
        tenant_id=grant.tenant_id,
        actor_type="operator",
        actor_id=member_id,
        category="copilot",
        action="direct_access.revoked",
        resource={
            "grant_id": str(grant.id),
            "chat_session_id": str(grant.chat_session_id),
            "tool_key": grant.tool_key,
        },
    )


@dataclass(frozen=True)
class DirectHold:
    """What a held direct-access call's approval carries (§8)."""

    #: Always the person's card (every write asks, §1). `department_id` in
    #: `direct_access` names the department whose own policy holds it too:
    #: its approvers are asked once the person approved
    #: (`approvals.service.decide_approval`).
    payload: dict[str, Any]


async def login_mark(db: AsyncSession, login: uuid.UUID | None) -> str | None:
    """Which account of which system a login leads to, to tell whether it is still the one a
    person said yes to: its id, and what is entered in it but its secrets."""
    if login is None:
        return None
    found: Any = await db.get(m.Credential, login, populate_existing=True)
    leads: Any = found.field_values if found is not None else None
    if found is None:
        found = await db.get(m.OAuthConnection, login, populate_existing=True)
        leads = [found.provider, found.account_label] if found is not None else None
    said = json.dumps([str(login), leads], sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()


async def direct_hold(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    conn: m.McpConnection | None,
    decision: Decision,
    direct: DirectAccessRun,
    login: uuid.UUID | None = None,
) -> DirectHold:
    """`login`: the one the call would run on. The person's yes is to a call on it
    (`runtime.approval_resume.Decisions`)."""
    from oc8.connections.access import ConnectionRequired, account_of, resolve_direct_access

    member = await db.get(m.OrgMember, direct.member_id, populate_existing=True)
    name = (member.display_name or member.subject) if member is not None else ""
    account: str | None = None
    label = conn.name if conn is not None else ""
    if conn is not None:
        integration = integration_for_connection(conn)
        label = integration.label if integration is not None else conn.name
        try:
            # The account the held call will use: a write needs a department
            # granting modify (the decision's own right).
            right: Literal["read", "modify"] = (
                "modify" if decision.context.get("right") == "modify" else "read"
            )
            account = account_of(
                await resolve_direct_access(db, member_id=direct.member_id, conn=conn, right=right)
            )
        except (ConnectionRequired, PermissionError):
            account = None
    holding = uuid_or_none(decision.context.get(HOLDING_DEPARTMENT))
    return DirectHold(
        payload={
            "member_id": str(direct.member_id),
            "member_name": name,
            "session_id": str(direct.session_id),
            "tool_key": conn.name if conn is not None else "",
            "label": label,
            "account": account,
            "login": await login_mark(db, login),
            # The person's card, always; a holding department decides after
            # them (`approvals.repo.department_after_person`).
            "decider": "member",
            "department_id": str(holding) if holding is not None else None,
        },
    )


async def web_hold(
    db: AsyncSession, *, direct: DirectAccessRun, agent: m.Agent, scope: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """A web-access ask (`b_web_access`) raised on a member's own chat turn
    (`own_chat_turn`), as that person's card: (title, payload additions,
    `raise_approval` kwargs). The direct-access card's shape (`direct_hold`):
    the person decides first, filed in no department and announced to them
    -- which is what lets them "always allow" the host
    (`approvals.allow_rules`).

    An agent that works in a department keeps that department's stage, as
    `direct_hold` keeps a holding department's: once the person approved
    (themselves or by a rule, which only ever answers the person's card),
    the agent's department approvers are asked
    (`approvals.repo.department_after_person`). No second stage for the
    Copilot (the tenant assistant), which acts for the person alone, nor for
    a personal agent in its owner's chat, whose department's card only that
    same owner would decide."""
    from oc8.agent.harness.stages.b_web_access import WEB_SEARCH_SCOPE
    from oc8.runtime.fencing import one_line

    member = await db.get(m.OrgMember, direct.member_id)
    name = (member.display_name or member.subject) if member is not None else ""
    who = one_line(agent.name, 120)
    if scope == WEB_SEARCH_SCOPE:
        label = "web search"
        title, title_de = f"{who} wants to search the web", f"{who} möchte im Web suchen"
    else:
        label = one_line(scope, 120)
        title, title_de = f"{who} wants to open {label}", f"{who} möchte {label} öffnen"
    holding = None if agent.is_tenant_assistant else agent.department_id
    if holding is not None:
        from oc8.models.core import DEPARTMENT_KIND_PERSONAL

        department = await db.get(m.Department, holding)
        if (
            department is not None
            and department.kind == DEPARTMENT_KIND_PERSONAL
            and department.owner_member_id == direct.member_id
        ):
            # A personal agent in its owner's own chat: the department's stage
            # would ask the same person again (only its owner decides a
            # personal department's card), and no rule could ever answer it.
            holding = None
    extra: dict[str, Any] = {
        "direct_access": {
            "member_id": str(direct.member_id),
            "member_name": name,
            "session_id": str(direct.session_id),
            "tool_key": "",
            "label": label,
            "account": None,
            # The person's card, always; the agent's department decides
            # after them (none for the Copilot).
            "decider": "member",
            "department_id": str(holding) if holding is not None else None,
            # What makes this the person's WEB card (`approvals.repo.
            # is_member_web_card`).
            "web_scope": scope,
        },
        "i18n": {"de": {"title": title_de}},
    }
    kwargs: dict[str, Any] = {"department_id": None, "announce_to_member": direct.member_id}
    return title, extra, kwargs
