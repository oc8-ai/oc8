"""Which account a run's tool call acts through (connections design).

`legacy`: the McpConnection's own configuration, unchanged (a department's
app-only setup, a pinned login, an unconsolidated department row, a tool that
is no connectable integration). `oauth` / `credential`: one OAuth connection
or credential, chosen in one order for agents and the Copilot
(`connections.login.resolve_login`). Anything else raises ConnectionRequired:
there is no fallback to another person's account.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import snapshot_agent
from oc8.connections.acting import (
    ACTING_PERSON_WITHHELD,
    ActingPerson,
    needs_say_so,
    resolve_acting_person,
)
from oc8.connections.blocked import Blocks, blocked_by, load_blocks
from oc8.connections.integrations import (
    Integration,
    integration_enabled,
    integration_for_connection,
)
from oc8.data_rights.areas import CUSTOM_CAPA_KEY
from oc8.runtime.person import person_context

if TYPE_CHECKING:
    from oc8.connections.login import LoginChoice
    from oc8.data_rights.asker import Asker


#: Reasons a listing reports as a notice (`ConnectionRequired.is_notice`).
NOTICE_REASONS: frozenset[str] = frozenset(
    {"incomplete", "ambiguous", "update_required", "login_unusable"}
)


def under(names: Collection[str]) -> str:
    """By which entry of the list an administrator would end the block; "" for its own."""
    return f" (blocked under the name {', '.join(map(repr, sorted(names)))})" if names else ""


class ConnectionRequired(Exception):
    """The call needs an account that is not available. `str()` is for the
    model; `as_context()` is what the run records for the UI."""

    def __init__(
        self,
        integration: Integration,
        reason: str,
        *,
        missing: Sequence[str] = (),
        blocked_as: Collection[str] = (),
    ) -> None:
        self.integration = integration
        self.reason = reason
        #: `incomplete`: the required field keys the login leaves empty.
        self.missing = list(missing)
        #: `blocked`: the names an administrator finds the block by, where they are others
        #: than the system's own.
        self.blocked_as = sorted({*blocked_as} - {integration.tool_key, integration.label})
        super().__init__(self._message())

    def _message(self) -> str:
        what = (
            f"the person's {self.integration.label} account"
            if self.integration.kind == "oauth"
            else f"a {self.integration.label} login"
        )
        if self.reason == "schedule_without_owner":
            return (
                f"connection_required: this schedule has no owner, "
                f"so it cannot act through {what}. "
                "It must be saved once again by the person whose account it should use."
            )
        if self.reason == "schedule_needs_confirmation":
            return (
                f"connection_required: this agent changed since the schedule's creator last "
                f"saved it, so it cannot act through {what}. "
                "The creator must open and save the schedule again."
            )
        if self.reason == "trigger_without_person":
            return (
                f"connection_required: this trigger may act through {what} of its creator "
                "only if the creator allows it in the trigger's settings."
            )
        if self.reason == "no_acting_person":
            return (
                f"connection_required: nobody is working with this run, "
                f"so {what} cannot be chosen. "
                "An administrator can give this agent a fixed access."
            )
        if self.reason == "personal_account_withheld":
            return (
                "connection_required: this run acts for nobody because the run it came from "
                "withheld its person (for example a decision with someone else's instruction), "
                f"so it may not use the personal {self.integration.label} account of this "
                "agent's fixed access. Only an organisation account can be used here."
            )
        if self.reason == "needs_reauth":
            return (
                f"connection_required: {what} must be connected again. "
                "Tell the user to reconnect it under Connections."
            )
        if self.reason == "binding_needs_confirmation":
            return (
                f"connection_required: this agent's access to {self.integration.label} uses a "
                "person's account and was not confirmed since the agent last changed. "
                "The account's owner or an administrator must save the access setting again."
            )
        if self.reason == "incomplete":
            return (
                f"connection_required: The {self.integration.label} login is incomplete: "
                f"{', '.join(self.missing)} missing. "
                "Ask an admin to complete it under Settings → Connections."
            )
        if self.reason == "update_required":
            return (
                f"connection_required: The {self.integration.label} connection still starts "
                "another tool server than its capa ships, and that one does not support the "
                f"chosen login. Ask an admin to update {self.integration.label} under Capas, "
                "then try again. If the start command was set by hand, it must be changed to "
                "the capa's own."
            )
        if self.reason == "login_unusable":
            return (
                f"connection_required: the login chosen for {self.integration.label} is gone "
                "or a person's own, so it is not used. "
                "An administrator can choose another one for this agent."
            )
        if self.reason == "blocked":
            return (
                f"connection_required: an administrator does not allow people's own "
                f"{self.integration.label} logins to be used here{under(self.blocked_as)}. "
                "Do not ask anybody to connect it, and do not try another way."
            )
        if self.reason == "read_only":
            return (
                f"connection_required: the {self.integration.label} login this conversation "
                "uses was chosen for reading; no department of the person grants writing "
                "through it."
            )
        if self.reason == "ambiguous":
            return (
                f"connection_required: Several {self.integration.label} logins are enabled "
                "for this department and the agent has none chosen."
            )
        if self.reason == "not_configured":
            return (
                f"connection_required: no access to {self.integration.label} "
                "is set up for this agent."
            )
        return (
            f"connection_required: this task needs {what}, which is not connected. "
            "Tell the user to connect it under Connections."
        )

    @property
    def is_notice(self) -> bool:
        """An admin's configuration error (an incomplete login, several
        logins and none chosen, a chosen one that is gone or a person's own, a
        capa that needs its update): stable for the run, so a listing reports
        it as a quiet notice instead of a connect prompt."""
        return self.reason in NOTICE_REASONS

    def as_notice(self, tool: str) -> dict[str, Any]:
        """What a run records under `tool_notices` for the tool `tool`."""
        return {
            "tool": tool,
            "integration": self.integration.name,
            "label": self.integration.label,
            "reason": self.reason,
            "missing": list(self.missing),
        }

    def as_context(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "integration": self.integration.name,
            "provider": self.integration.provider,
            "label": self.integration.label,
            "reason": self.reason,
        }
        if self.reason == "incomplete":
            out["missing"] = list(self.missing)
        if self.blocked_as:
            out["blockedAs"] = list(self.blocked_as)
        return out


#: Said to Oscar in a follow-up its person planned with him as he was before (`schedule_confirmed`).
FOLLOWUP_UNCONFIRMED: Final = (
    "The person has not confirmed you as you are now for this follow-up, so it may "
    "not use their own logins. If you need one for it, say that they have to plan it "
    "anew in a message of their own."
)


class LoginStands(PermissionError):
    """The person's own login is there, but the turn that began on theirs does not go on with
    it. No `ConnectionRequired`: there is nothing they have to connect."""

    def __init__(self, integration: Integration, text: str) -> None:
        self.integration = integration
        super().__init__(text)


@dataclass(frozen=True)
class ToolAccess:
    kind: str  # "legacy" | "oauth" | "credential"
    integration: Integration | None
    on_behalf_of: uuid.UUID | None
    oauth_connection: m.OAuthConnection | None = None
    credential: m.Credential | None = None
    #: The right the account was resolved for. "read": a Copilot login lent by
    #: a department granting only read -- no call needing more may use it. An
    #: agent's account is not chosen per right ("modify").
    right: Literal["read", "modify"] = "modify"


async def single_organisation_credential(
    db: AsyncSession, credential_type: str
) -> m.Credential | None:
    rows = (
        (
            await db.execute(
                select(m.Credential)
                .where(
                    m.Credential.credential_type == credential_type,
                    m.Credential.owner_member_id.is_(None),
                )
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    return rows[0] if len(rows) == 1 else None


async def resolve_tool_access(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str | None = None,
    right: Literal["read", "modify"] | None = None,
    asker: Asker | None = None,
) -> ToolAccess:
    """`tool`: the call this access serves -- a Copilot direct-access write
    needs a department granting `modify`. `"*"`: a bridge serving every call
    of the run (`whole_bridge_access`). None: a listing or an env lookup
    (`read`). `right` overrides what `tool` implies (a core tool reading
    through the connection). `asker`: as `agent_login`."""
    if agent.is_tenant_assistant:
        return await _oscars_access(db, run=run, agent=agent, conn=conn, tool=tool, right=right)
    acting, integration, choice = await agent_login(
        db, run=run, agent=agent, conn=conn, asker=asker
    )
    if integration is None or choice is None:
        return ToolAccess("legacy", None, acting.member_id)
    return _to_access(choice, integration, acting.member_id)


async def _oscars_access(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str | None,
    right: Literal["read", "modify"] | None,
) -> ToolAccess:
    """Oscar's two ways, in this order: the person's own login, else what a department of
    theirs lends in a conversation where they allowed it. He has no login of his own to fall
    back to: without either the call is refused."""
    # Deferred: direct_access -> usable -> access would be a cycle at import.
    from oc8.connections.direct_access import active_grant, direct_access_run, is_members_session

    direct = direct_access_run(run, agent)
    integration = integration_for_connection(conn)
    # Once for all that is asked of this one call.
    blocks = await load_blocks(db, conn.tenant_id)
    if (blocked := await blocked_login(db, conn, blocks=blocks)) is not None:
        raise blocked
    # A run that only asks which login there would be (`live_chat`) has no conversation.
    is_stored = run.id is not None
    if direct is None or (is_stored and not await is_members_session(db, direct)):
        raise _refused(conn, integration, "not_connected")
    own = await own_access(db, member_id=direct.member_id, conn=conn, blocks=blocks)
    if own is not None:
        if direct.door == "followup" and not await schedule_confirmed(db, run):
            raise _refused(conn, integration, "schedule_needs_confirmation")
        if right is None and tool == "*":
            needed: Literal["read", "modify"] = (
                "modify" if direct.may_change and can_write(conn) else "read"
            )
        else:
            needed = right or call_right(conn, tool)
        if needed == "modify" and not direct.may_change:
            raise _refused(conn, integration, "read_only")
        return replace(own, right=needed)
    # Only in the web chat, and the grant must be this person's own (fail closed): a grant
    # row of another member never lends its account.
    grant = (
        await active_grant(db, session_id=direct.session_id, tool_key=conn.name, run=run)
        if direct.door == "web"
        else None
    )
    if grant is None or grant.member_id != direct.member_id:
        raise _refused(conn, integration, "not_connected")
    if right is None and tool == "*":
        return await whole_bridge_access(db, member_id=direct.member_id, conn=conn, blocks=blocks)
    return await resolve_direct_access(
        db,
        member_id=direct.member_id,
        conn=conn,
        right=right or call_right(conn, tool),
        blocks=blocks,
    )


def _refused(
    conn: m.McpConnection, integration: Integration | None, reason: str
) -> ConnectionRequired | PermissionError:
    if integration is None:
        return PermissionError(f"{conn.name!r} is not usable by the person this run acts for")
    return ConnectionRequired(integration, reason)


async def own_access(
    db: AsyncSession, *, member_id: uuid.UUID, conn: m.McpConnection, blocks: Blocks
) -> ToolAccess | None:
    """The person's own login through `conn`, and nothing else: None without one, or when it
    may not be used."""
    from oc8.connections.login import own_login

    integration = integration_for_connection(conn)
    if integration is None or not await integration_enabled(db, integration):
        return None
    member = await db.get(m.OrgMember, member_id, populate_existing=True)
    if member is None or member.deleted_at is not None or member.tenant_id != conn.tenant_id:
        return None
    choice = await own_login(db, integration, member_id, blocks=blocks)
    return None if choice is None else _to_access(choice, integration, member_id)


async def own_login_gone(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
    conn: m.McpConnection,
    unreached_by: m.AgentRun | None = None,
    followup: bool = False,
) -> ConnectionRequired | LoginStands | None:
    """Why the person's own login a turn began on can be used through `conn` no more: what they
    are told of a call that was to run on it. None: not of a system one can connect.

    The caller found another login than the turn's, or that `unreached_by` (a `followup`?)
    does not reach the system on their own login: that says nothing about the login itself."""
    integration = integration_for_connection(conn)
    if integration is None:
        return None
    if names := await blocked_by(db, conn):
        return ConnectionRequired(integration, "blocked", blocked_as=names)
    if not await integration_enabled(db, integration):
        return ConnectionRequired(integration, "not_configured")
    try:
        await _user(db, integration, ActingPerson(member_id))
    except ConnectionRequired as exc:
        return exc
    label = integration.label
    if unreached_by is None:
        return LoginStands(
            integration,
            f"the person's own {label} login changed while this turn was running. The new one "
            "works from their next message on. Tell them so, and do not ask them to connect it.",
        )
    if followup and not await schedule_confirmed(db, unreached_by):
        return LoginStands(integration, FOLLOWUP_UNCONFIRMED)
    return LoginStands(
        integration,
        f"the person's own {label} login is still there, but {label} can no longer be reached "
        "with it from here. Tell them so, and do not ask them to connect it.",
    )


async def blocked_login(
    db: AsyncSession, conn: m.McpConnection, *, blocks: Blocks | None = None
) -> ConnectionRequired | PermissionError | None:
    """Why no person's own login may be used through `conn`. None: an administrator allows it."""
    from oc8.connections.integrations import integration_of_row

    if not (names := await blocked_by(db, conn, blocks=blocks)):
        return None
    integration = integration_of_row(conn)
    if integration is None:
        return PermissionError(
            f"an administrator does not allow people's own logins to {conn.name!r} to be used "
            f"here{under(names - {conn.name})}. Do not try another way."
        )
    return ConnectionRequired(integration, "blocked", blocked_as=names)


async def _refuse_blocked(
    db: AsyncSession, conn: m.McpConnection, access: ToolAccess, *, blocks: Blocks | None = None
) -> None:
    """An agent, too, uses no person's own login to a blocked system. It goes on with one of
    the organisation."""
    from oc8.data_rights.decide import login_behind

    _, owner = await login_behind(db, conn, access)
    if owner is None:
        return
    if (blocked := await blocked_login(db, conn, blocks=blocks)) is not None:
        raise blocked


def live_chat(agent: m.Agent, person: uuid.UUID | None) -> m.AgentRun:
    """A run like the person's own live web chat with the agent -- never
    stored -- so that a login is chosen exactly as such a run would. None: a
    chat nobody identified wrote in."""
    context = {"chat_session_id": str(uuid.uuid4()), "door": "web"}
    if person is not None:
        context["on_behalf_of"] = str(person)
    return m.AgentRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        agent_version_id=agent.current_version_id,
        source="chat",
        context=context,
    )


def triggered_run(agent: m.Agent, trigger: m.Trigger) -> m.AgentRun:
    """A run like the one `trigger` starts of the agent when it fires -- never
    stored -- for the login it would use."""
    return m.AgentRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        agent_version_id=agent.current_version_id,
        source=trigger.kind,
        context={"trigger_id": str(trigger.id)},
    )


async def agent_login(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    asker: Asker | None = None,
) -> tuple[ActingPerson, Integration | None, LoginChoice | None]:
    """The login an agent's run uses through `conn` (no Copilot direct
    access): who acts, the integration (None: not a connectable one, the
    row's own config applies) and the resolver's choice. Raises
    `ConnectionRequired` as the run would. The one path for the runtime and
    for showing which login a tool uses. `asker`: who asks, when the caller
    knows it (else `resolve_asker`)."""
    from oc8.connections.login import asker_with_own_login, resolve_login

    acting = await resolve_acting_person(db, run)
    integration = integration_for_connection(conn)
    if integration is None:
        await _refuse_blocked(db, conn, ToolAccess("legacy", None, acting.member_id))
        return acting, None, None
    if not await integration_enabled(db, integration):
        # Disabling keeps the plugin's rows (there is no uninstall): its tools
        # act through nobody's account until it is enabled again.
        raise ConnectionRequired(integration, "not_configured")
    member_id = await asker_with_own_login(db, run, asker)
    blocks = await load_blocks(db, conn.tenant_id) if member_id is not None else None
    choice = await resolve_login(
        db,
        agent=agent,
        integration=integration,
        conn=conn,
        live_member_id=member_id,
        department_ids=[agent.department_id],
        right="read",
        run=run,
        acting=acting,
        blocks=blocks,
    )
    await _refuse_blocked(db, conn, _to_access(choice, integration, None), blocks=blocks)
    login = choice.oauth_connection or choice.credential
    if member_id is not None and login is not None and login.owner_member_id == member_id:
        # The asking person's own login: they are the one it acts for.
        acting = ActingPerson(member_id)
    return acting, integration, choice


def declared_scopes(conn: m.McpConnection) -> dict[str, Any] | None:
    """The connection's read/modify classification: its manifest's, else a
    dict stored on the row."""
    from oc8.capas.discovery import resolve_tool_pack_connection

    cfg = conn.config if isinstance(conn.config, dict) else {}
    declared = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if declared is not None and isinstance(declared.scopes, dict):
        return declared.scopes
    return conn.scopes if isinstance(conn.scopes, dict) else None


def call_right(conn: m.McpConnection, tool: str | None) -> Literal["read", "modify"]:
    """The right a call of `tool` needs (the connection's declared scopes;
    unknown: modify). No tool (a listing, an env lookup): read."""
    from oc8.authz.pdp import required_right

    if tool is None or tool == "*":
        return "read"
    return "modify" if required_right(tool, declared_scopes(conn)) == "modify" else "read"


def can_write(conn: m.McpConnection) -> bool:
    """Whether the connection declares a tool needing more than read (no
    classification at all: every tool counts as modify)."""
    scopes = declared_scopes(conn)
    if not scopes:
        return True
    return any(right != "read" and names for right, names in scopes.items())


async def whole_bridge_access(
    db: AsyncSession, *, member_id: uuid.UUID, conn: m.McpConnection, blocks: Blocks | None = None
) -> ToolAccess:
    """A Copilot bridge serving every call of the run: resolved for `modify`
    when the tool can write, else -- or when no department of the person
    grants modify -- for `read`. The access records the right; a call needing
    more is refused on that bridge."""
    if can_write(conn):
        try:
            return await resolve_direct_access(
                db, member_id=member_id, conn=conn, right="modify", blocks=blocks
            )
        except (ConnectionRequired, PermissionError):
            pass
    return await resolve_direct_access(
        db, member_id=member_id, conn=conn, right="read", blocks=blocks
    )


def _to_access(
    choice: LoginChoice,
    integration: Integration,
    on_behalf_of: uuid.UUID | None,
    right: Literal["read", "modify"] = "modify",
) -> ToolAccess:
    if choice.oauth_connection is not None:
        return ToolAccess(
            "oauth",
            integration,
            on_behalf_of,
            oauth_connection=choice.oauth_connection,
            right=right,
        )
    if choice.credential is not None:
        return ToolAccess(
            "credential", integration, on_behalf_of, credential=choice.credential, right=right
        )
    return ToolAccess("legacy", integration, on_behalf_of, right=right)


async def _require_schedule_confirmed(
    db: AsyncSession, run: m.AgentRun, integration: Integration, owner: uuid.UUID | None
) -> None:
    """A person's own account (`owner` set), in a run a trigger started, only
    for the agent the trigger's creator last saved. An organisation's account
    is not theirs to confirm."""
    if owner is not None and not await schedule_confirmed(db, run):
        raise ConnectionRequired(integration, "schedule_needs_confirmation")


async def department_targets(db: AsyncSession, agent: m.Agent, tool_key: str) -> list[uuid.UUID]:
    """The accounts the agent's own department already set up for this tool:
    the logins granted to this agent alone (`credential_agent`, listed first),
    the organisation logins enabled for its department, and -- while
    unconsolidated -- the OAuth connection or pinned login of a row it still
    owns. An agent without a department has only its own grants."""
    from oc8.connections.integrations import enabled_tool_pack_connection
    from oc8.credentials.enablement import enabled_credentials

    out: list[uuid.UUID] = []
    integration: Integration | None = None
    if agent.department_id is not None:
        owned = (
            await db.execute(
                select(m.McpConnection).where(
                    m.McpConnection.name == tool_key,
                    m.McpConnection.department_id == agent.department_id,
                )
            )
        ).scalars()
        for conn in owned:
            integration = integration or integration_for_connection(conn)
            cfg = conn.config if isinstance(conn.config, dict) else {}
            for raw in (cfg.get("oauth_connection_id"), conn.credential_id):
                if raw is None:
                    continue
                try:
                    out.append(raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw)))
                except ValueError:
                    continue
    grants = (
        await db.execute(
            select(m.Credential.id, m.Credential.credential_type)
            .join(m.CredentialAgent, m.CredentialAgent.credential_id == m.Credential.id)
            .where(m.CredentialAgent.agent_id == agent.id)
            .order_by(m.Credential.created_at, m.Credential.name, m.Credential.id)
        )
    ).all()
    if integration is None and (grants or agent.department_id is not None):
        template = await enabled_tool_pack_connection(db, tool_key)
        integration = template[2] if template is not None else None
    credential_type = integration.credential_type if integration is not None else None
    if not credential_type:
        return out
    granted = [cred_id for cred_id, kind in grants if kind == credential_type]
    if agent.department_id is not None:
        out.extend(
            cred.id
            for cred in await enabled_credentials(
                db, credential_type=credential_type, department_id=agent.department_id
            )
        )
    return granted + [target for target in out if target not in granted]


async def binding_fingerprint(
    db: AsyncSession,
    agent: m.Agent,
    tool_key: str | None,
    *,
    version_id: uuid.UUID | None,
    legacy: bool = False,
) -> str:
    """What the person who confirmed a binding to their own account saw: the
    agent version (or, for an agent without one, its working copy), the
    skills the agent (or its department or the whole organisation) gets, the
    department's frame and the department's setup of this tool. Anything else
    (status, routing hints) does not change it. The setup is hashed whole: the
    result is a digest, and the config holds references, not secret values.
    `tool_key` None: the department's setup of every tool (a trigger's runs
    may use any of them).

    A tool the department owns no row of any more (consolidated: one shared
    row, logins enabled for departments) is hashed through what the agent
    reaches instead (`_shared_setup`): the shared row, the agent's access
    row and the logins the resolver could pick. Otherwise a change to the
    shared row or to the login used would leave a confirmation standing.
    `legacy`: the digest without that part, as stored before (consolidation
    accepts a confirmation stamped that way once, `connections.consolidate`)."""
    assignments = (
        await db.execute(
            select(m.SkillAssignment).where(
                m.SkillAssignment.deleted_at.is_(None),
                (m.SkillAssignment.agent_id == agent.id)
                | (m.SkillAssignment.department_id == agent.department_id)
                | (
                    m.SkillAssignment.agent_id.is_(None) & m.SkillAssignment.department_id.is_(None)
                ),
            )
        )
    ).scalars()
    skills = sorted(
        [
            str(a.id),
            str(a.skill_version_id),
            bool(a.enabled),
            a.overrides,
            a.updated_at.isoformat() if a.updated_at else None,
        ]
        for a in assignments
    )
    from oc8.guardrails.legacy_view import department_view

    dept = await db.get(m.Department, agent.department_id)
    setup, shared = await _setup_parts(db, agent, dept, tool_key, with_shared=not legacy)
    payload: dict[str, Any] = {
        "version": str(version_id) if version_id else await _confirmed_snapshot(db, agent),
        "skills": skills,
        # As they read before migration 0166 (`legacy_view.department_view`).
        "department": None if dept is None else [dept.goal, *await department_view(db, dept)],
        "setup": setup,
    }
    if shared:
        # Only present when non-empty: an unconsolidated department's digest
        # stays exactly what it was.
        payload["shared"] = shared
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


async def _confirmed_snapshot(db: AsyncSession, agent: m.Agent) -> dict[str, Any]:
    """The working copy as the digest has always hashed it: without
    `guardrails`, which joined the snapshot later (0163) and is filled by
    migration 0164 -- with it, every stored digest would break."""
    from oc8.guardrails.legacy_view import legacy_view

    snapshot = await snapshot_agent(db, agent)
    snapshot.pop("guardrails", None)
    # And as it read before migration 0165 took the old guardrail settings
    # out of the narrowing and definition (`guardrails.legacy_view`).
    return await legacy_view(db, agent, snapshot, None)


async def _setup_parts(
    db: AsyncSession,
    agent: m.Agent,
    dept: m.Department | None,
    tool_key: str | None,
    *,
    with_shared: bool = True,
) -> tuple[list[Any], list[Any]]:
    """The department's setup of `tool_key` (every tool when None), as the
    binding fingerprint hashes it: the rows the department owns (`setup`)
    and what a consolidated tool's run uses (`shared`, `_shared_setup`;
    empty without `with_shared`)."""
    # The rows the department owns, as before the one-row-per-tool change:
    # a stored confirmation (a trigger's, a binding's) must stay valid for
    # a tenant whose setups did not change. Consolidation re-stamps them.
    which = select(m.McpConnection).where(m.McpConnection.department_id == agent.department_id)
    if tool_key is not None:
        which = which.where(m.McpConnection.name == tool_key)
    conns = list((await db.execute(which)).scalars())
    setup = sorted(
        [str(c.id), str(c.credential_id), c.server_url, c.transport, c.scopes, _hashed_config(c)]
        for c in conns
    )
    shared: list[Any] = []
    if with_shared:
        shared = await _shared_setup(db, agent, dept, tool_key, owned={c.name for c in conns})
    return setup, shared


def _hashed_config(conn: m.McpConnection) -> dict[str, Any]:
    """The row's config as a confirmation hashes it: without the server's mark
    on a custom capa's row, which older rows got later, so that marking one
    breaks no stored digest."""
    return {k: v for k, v in (conn.config or {}).items() if k != CUSTOM_CAPA_KEY}


def _frame_tools(dept: m.Department | None) -> list[str]:
    """The tool names the department's frame enables."""
    frame = dept.frame if dept is not None and isinstance(dept.frame, dict) else {}
    tools = frame.get("tools") if isinstance(frame.get("tools"), dict) else {}
    return sorted(
        key
        for key, policy in (tools or {}).items()
        if isinstance(policy, dict) and policy.get("enabled")
    )


async def _shared_setup(
    db: AsyncSession,
    agent: m.Agent,
    dept: m.Department | None,
    tool_key: str | None,
    *,
    owned: set[str],
) -> list[Any]:
    """What a consolidated tool's run uses, for each login tool the agent can
    reach (`tool_key`, or every tool its department's frame enables) that its
    department owns no row of: the tool's row (the shared one the run starts
    on -- or, before a first run created it, the manifest's, which is what
    that run creates) and the login the resolver uses (the agent's access
    row; else the organisation logins enabled for the department, else the
    organisation's single one). Definitions and ids only -- references,
    never secret values."""
    from oc8.capas.materialise import unbound_connection
    from oc8.connections.integrations import enabled_tool_pack_connection
    from oc8.connections.login import enabled_anywhere
    from oc8.connections.tool_connection import not_retired
    from oc8.credentials.enablement import enabled_credentials

    names = [tool_key] if tool_key is not None else _frame_tools(dept)
    out: list[Any] = []
    for name in names:
        if name in owned:
            continue
        row = await db.scalar(
            select(m.McpConnection)
            .where(
                m.McpConnection.name == name,
                m.McpConnection.department_id.is_(None),
                m.McpConnection.credential_id.is_(None),
                not_retired(),
            )
            .order_by(m.McpConnection.created_at, m.McpConnection.id)
            .limit(1)
        )
        integration = integration_for_connection(row) if row is not None else None
        if row is None or integration is None:
            template = await enabled_tool_pack_connection(db, name)
            if template is not None:
                manifest, pack_conn, integration = template
                if row is None:
                    row = unbound_connection(
                        tenant_id=agent.tenant_id, manifest=manifest, conn=pack_conn
                    )
        if integration is None or integration.kind != "credential":
            # Only login tools: a sign-in tool's account is the person's own
            # or its department's app-only row, hashed as before.
            continue
        assert integration.credential_type is not None
        access = await db.scalar(
            select(m.AgentToolAccess).where(
                m.AgentToolAccess.agent_id == agent.id, m.AgentToolAccess.tool_key == name
            )
        )
        used: list[Any]
        if access is not None:
            used = [access.mode, str(access.credential_id), str(access.oauth_connection_id)]
        else:
            used = []
            if agent.department_id is not None:
                used = [
                    str(c.id)
                    for c in await enabled_credentials(
                        db,
                        credential_type=integration.credential_type,
                        department_id=agent.department_id,
                    )
                ]
            if not used and not await enabled_anywhere(db, integration.credential_type):
                only = await single_organisation_credential(db, integration.credential_type)
                if only is not None:
                    used = [str(only.id)]
        definition = (
            None
            if row is None
            else [row.server_url, row.transport, row.scopes, _hashed_config(row)]
        )
        if definition is not None or used:
            out.append([name, definition, used])
    return out


async def trigger_fingerprint(
    db: AsyncSession, trigger: m.Trigger, *, version_id: uuid.UUID | None = None
) -> str | None:
    """What a trigger's creator saw of its agent when they last saved it (the
    binding fingerprint over every tool). `version_id`: the version a run
    executes; default the agent's published one. None: the agent is gone, or
    the trigger is a flow's schedule or webhook, which names none."""
    if trigger.agent_id is None:
        return None
    agent = await db.get(m.Agent, trigger.agent_id)
    if agent is None or agent.tenant_id != trigger.tenant_id:
        return None
    return await binding_fingerprint(
        db, agent, None, version_id=version_id or agent.current_version_id
    )


def _trigger_ids(run: m.AgentRun) -> list[object]:
    """The triggers a run descends from: its own (a schedule's run, a
    delegated sub-run or wake-up carrying it) and a Copilot follow-up's."""
    ctx = run.context if isinstance(run.context, dict) else {}
    raws: list[object] = [ctx.get("trigger_id")]
    followup = ctx.get("followup")
    if isinstance(followup, dict):
        raws.append(followup.get("trigger_id"))
    return [raw for raw in raws if raw is not None]


def is_triggered(run: m.AgentRun) -> bool:
    """Whether a trigger is behind the run (`_trigger_ids`)."""
    return bool(_trigger_ids(run))


async def _confirmable_triggers(db: AsyncSession, run: m.AgentRun) -> list[m.Trigger] | None:
    """The triggers behind the run, or None when one of them can lend `run` no
    account whatever its agent looks like now: it is gone, saved before
    fingerprints existed (NULL), a flow's without its creator's
    `acts_for_creator`, or another agent's than the run's."""
    triggers: list[m.Trigger] = []
    for raw in _trigger_ids(run):
        try:
            trigger = await db.get(m.Trigger, uuid.UUID(str(raw)))
        except ValueError:
            return None
        if trigger is None or trigger.tenant_id != run.tenant_id:
            return None
        if trigger.access_fingerprint is None:
            return None
        if trigger.flow_id is not None and not trigger.acts_for_creator:
            # A flow's stage runs carry its trigger, whose creator's account
            # they reach only when the creator said so -- and then only for
            # the agent the trigger listens through (below): a flow's
            # schedule or webhook names none, so it never does.
            return None
        if run.agent_id != trigger.agent_id:
            # A delegate (or a decision follow-up's agent) is not what the
            # creator saw: their own account stays with the trigger's agent.
            return None
        triggers.append(trigger)
    return triggers


async def schedule_confirmed(db: AsyncSession, run: m.AgentRun) -> bool:
    """A run a trigger started may use a person's own account only when it is
    the trigger's own agent and that agent is what its creator last saved
    (`_confirmable_triggers`, and the fingerprint stored on the trigger). An
    admin change since that only tightens keeps it (`trigger_confirmed`)."""
    # Deferred: confirmation builds on this module.
    from oc8.connections.confirmation import trigger_confirmed

    triggers = await _confirmable_triggers(db, run)
    if triggers is None:
        return False
    for trigger in triggers:
        if not await trigger_confirmed(db, trigger, version_id=run.agent_version_id):
            return False
    return True


async def _trigger_owner_ok(db: AsyncSession, run: m.AgentRun, owner: uuid.UUID) -> bool:
    """A run a trigger started (a schedule, a webhook, an event, a Copilot
    follow-up) acts through a person's account only if that person created
    the trigger. A webhook or event trigger, which anyone who reaches it can
    fire, and any flow's trigger additionally need its creator's explicit
    `acts_for_creator` (`acting.needs_say_so`)."""
    ctx = run.context if isinstance(run.context, dict) else {}
    followup = ctx.get("followup")
    raws = [ctx.get("trigger_id")]
    if isinstance(followup, dict):
        raws.append(followup.get("trigger_id"))
    for raw in raws:
        if raw is None:
            continue
        try:
            trigger = await db.get(m.Trigger, uuid.UUID(str(raw)))
        except ValueError:
            return False
        if trigger is None or trigger.created_by_member_id != owner:
            return False
        if needs_say_so(trigger) and not trigger.acts_for_creator:
            return False
    return True


async def lent_account(db: AsyncSession, run: m.AgentRun) -> uuid.UUID | None:
    """The member whose own account `run` may use as things are now, or None:
    whom it acts for, and with a trigger behind it only on that trigger's terms
    (a flow's stage run names the trigger's creator, agreed or not). Whether
    the agent changed since its creator saw it is left to the call that needs
    the account (`schedule_confirmed`): it hashes the agent's whole setup."""
    member_id = (await resolve_acting_person(db, run)).member_id
    if member_id is None or not await _trigger_owner_ok(db, run, member_id):
        return None
    if await _confirmable_triggers(db, run) is None:
        return None
    return member_id


async def unconfirmed_reason(
    db: AsyncSession,
    row: m.AgentToolAccess,
    agent: m.Agent,
    tool_key: str,
    target_id: uuid.UUID,
    owner: uuid.UUID | None,
    *,
    version_id: uuid.UUID | None,
) -> str | None:
    """Why a fixed binding is not (or no longer) confirmed, or None when it is.
    `not_confirmed`: neither an administrator nor (for a person's account) its
    owner chose it. `agent_changed`: a person's account, and the agent changed
    since it was confirmed in more than a tightening (`confirmation_holds`).
    A trigger's own conditions are per run, not here."""
    if owner is None:
        # An organisation account: an administrator chose it, or it still is
        # the department's own setup.
        if row.set_with_manage or target_id in await department_targets(db, agent, tool_key):
            return None
        return "not_confirmed"
    # A person's own account: that person (or an administrator) chose it and
    # the agent is unchanged since.
    if not (row.set_with_manage or row.set_by_member_id == owner):
        return "not_confirmed"
    # Deferred: confirmation builds on this module.
    from oc8.connections.confirmation import confirmation_holds

    if not await confirmation_holds(
        db,
        agent,
        tool_key,
        version_id=version_id,
        digest=row.binding_fingerprint,
        split=row.binding_split,
    ):
        return "agent_changed"
    return None


async def _consented(
    db: AsyncSession,
    row: m.AgentToolAccess,
    agent: m.Agent,
    run: m.AgentRun,
    tool_key: str,
    target_id: uuid.UUID,
    owner: uuid.UUID | None,
) -> bool:
    reason = await unconfirmed_reason(
        db,
        row,
        agent,
        tool_key,
        target_id,
        owner,
        version_id=run.agent_version_id or agent.current_version_id,
    )
    if reason is not None:
        return False
    # A schedule or trigger acts through a person's account only if it is theirs.
    return owner is None or await _trigger_owner_ok(db, run, owner)


def _refuse_withheld_personal(
    run: m.AgentRun, integration: Integration, owner: uuid.UUID | None
) -> None:
    """A run whose person was withheld (an approver's own words, and every
    delegation or wake-up carried from it) acts for nobody on purpose: a fixed
    binding must not hand it a member's own account through the back door.
    An organisation account stays usable. A run that acts for nobody for
    another reason (a schedule, a webhook) keeps the binding's consent rules."""
    if owner is not None and person_context(run).get(ACTING_PERSON_WITHHELD):
        raise ConnectionRequired(integration, "personal_account_withheld")


async def _fixed(
    db: AsyncSession,
    row: m.AgentToolAccess,
    agent: m.Agent,
    run: m.AgentRun,
    tool_key: str,
    integration: Integration,
    acting: ActingPerson,
) -> ToolAccess:
    if integration.kind == "oauth" and row.oauth_connection_id is not None:
        target = await db.get(m.OAuthConnection, row.oauth_connection_id)
        if target is not None and target.provider == integration.provider:
            _refuse_withheld_personal(run, integration, target.owner_member_id)
            if target.status != "active":
                raise ConnectionRequired(integration, "needs_reauth")
            if not await _consented(
                db, row, agent, run, tool_key, target.id, target.owner_member_id
            ):
                raise ConnectionRequired(integration, "binding_needs_confirmation")
            await _require_schedule_confirmed(db, run, integration, target.owner_member_id)
            return ToolAccess("oauth", integration, acting.member_id, oauth_connection=target)
    if integration.kind == "credential" and row.credential_id is not None:
        cred = await db.get(m.Credential, row.credential_id)
        if cred is not None and cred.credential_type == integration.credential_type:
            _refuse_withheld_personal(run, integration, cred.owner_member_id)
            if not await _consented(db, row, agent, run, tool_key, cred.id, cred.owner_member_id):
                raise ConnectionRequired(integration, "binding_needs_confirmation")
            await _require_schedule_confirmed(db, run, integration, cred.owner_member_id)
            return ToolAccess("credential", integration, acting.member_id, credential=cred)
    # The target is gone (ON DELETE SET NULL) or never matched: refuse, never re-choose.
    raise ConnectionRequired(integration, "login_unusable")


def department_setup(conn: m.McpConnection, agent: m.Agent, integration: Integration) -> bool:
    """Whether `conn` is the agent's own department's setup of the integration
    (a login, or an app-only OAuth app) -- the default access when the agent
    has no access row."""
    cfg = conn.config if isinstance(conn.config, dict) else {}
    return (
        conn.department_id is not None
        and conn.department_id == agent.department_id
        and (integration.kind == "credential" or bool(cfg.get("oauth_connection_id")))
    )


async def _user(db: AsyncSession, integration: Integration, acting: ActingPerson) -> ToolAccess:
    if acting.member_id is None:
        raise ConnectionRequired(integration, acting.reason or "no_acting_person")
    if integration.kind == "oauth":
        rows = (
            (
                await db.execute(
                    select(m.OAuthConnection)
                    .where(
                        m.OAuthConnection.provider == integration.provider,
                        m.OAuthConnection.owner_member_id == acting.member_id,
                        m.OAuthConnection.grant_type == "authorization_code",
                    )
                    .order_by(m.OAuthConnection.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        active = next((r for r in rows if r.status == "active"), None)
        if active is None:
            raise ConnectionRequired(integration, "needs_reauth" if rows else "not_connected")
        return ToolAccess("oauth", integration, acting.member_id, oauth_connection=active)
    cred = await db.scalar(
        select(m.Credential)
        .where(
            m.Credential.credential_type == integration.credential_type,
            m.Credential.owner_member_id == acting.member_id,
        )
        .order_by(m.Credential.created_at.desc())
        .limit(1)
    )
    if cred is None:
        raise ConnectionRequired(integration, "not_connected")
    return ToolAccess("credential", integration, acting.member_id, credential=cred)


async def resolve_direct_access(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
    conn: m.McpConnection,
    right: Literal["read", "modify"] = "read",
    blocks: Blocks | None = None,
) -> ToolAccess:
    """The account a Copilot direct-access call uses (§4, unified connections
    "Resolver order (Copilot direct access)"): the person's own login; else a
    login enabled for a department of theirs whose frame grants `right`
    ("modify" for a write); else the organisation's single login. Another
    member's account, never."""
    from oc8.connections.login import resolve_login
    from oc8.connections.usable import member_departments_for, member_may_use

    integration = integration_for_connection(conn)
    if integration is None:
        # Not a connectable integration: it has one account, the organisation's.
        if await member_may_use(db, member_id=member_id, tool_key=conn.name, right=right):
            return ToolAccess("legacy", None, member_id, right=right)
        raise PermissionError(f"{conn.name!r} is not usable by the person this run acts for")
    if not await integration_enabled(db, integration):
        raise ConnectionRequired(integration, "not_configured")
    # The departments of the person's whose frame grants `right` -- not
    # gated on `member_may_use`, which already asks whether a login resolves:
    # the resolver itself must say why not (`ambiguous`, ...).
    granting = [
        dept
        for dept, policy in await member_departments_for(
            db, member_id=member_id, tool_key=conn.name
        )
        if policy.has_right(right)
    ]
    choice = await resolve_login(
        db,
        agent=None,
        integration=integration,
        conn=conn,
        live_member_id=member_id,
        department_ids=granting,
        right=right,
        blocks=blocks,
    )
    return _to_access(choice, integration, member_id, right)


def account_of(access: ToolAccess) -> Literal["own", "organisation"]:
    """Whose account a resolved access is, for the approval card (§8)."""
    owner = (
        access.oauth_connection.owner_member_id
        if access.oauth_connection is not None
        else access.credential.owner_member_id
        if access.credential is not None
        else None
    )
    return "own" if owner is not None and owner == access.on_behalf_of else "organisation"


async def connected_connections(db: AsyncSession) -> list[m.McpConnection]:
    """Every live connection the session's tenant has, whatever department it
    sits in. Row-level security already scopes the session to the tenant."""
    rows = await db.execute(select(m.McpConnection).where(m.McpConnection.connected.is_(True)))
    return list(rows.scalars())
