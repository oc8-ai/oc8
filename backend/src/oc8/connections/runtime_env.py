"""The environment one tool call's bridge is launched with, for one run.

Every launch path (MCP gateway, isolated-runtime step endpoint, in-process
engine) calls this instead of resolving the connection's stored config
directly: the run decides whose account the call uses (connections/access.py).

The launch says who the bridge acts as (`McpLaunchEnv.identity`): the person
the run acts for, the agent's department and the access right. Two people
never share a bridge process, because the person and the department are part
of the pool key (`mcp_pool.PoolKey`): a session started for one identity is
never given to another, even when both environments are byte-identical.
Every launch is pooled under it (`reusable=True`) -- a shared login, a
person's login and an OAuth token alike. A minted token is part of the key's
fingerprint, so a refreshed one is a new key on the first call that gets it.
Only the two listing fallbacks that start a bridge without any account stay
single use: a listing-only session is never what a call needs, and kept
beside the real one under the same identity its other fingerprint would
evict the real session each time listing and calls alternate.

Reuse never skips the access decision: it is made here, for every call,
before the pool is asked for a session.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.http_tools import resolve_http_login
from oc8.agent.mcp_client import resolve_auth_header
from oc8.agent.mcp_env import (
    OAUTH_DELEGATED_REF_PREFIX,
    resolve_mcp_env,
)
from oc8.agent.mcp_pool import NOBODY, SessionIdentity
from oc8.agent.mcp_requirements import wrap_with_requirements
from oc8.audit import append_event
from oc8.authz.pdp import ToolPolicy
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.capas.materialise import launch_of, tool_pack_row
from oc8.connections.access import (
    ConnectionRequired,
    ToolAccess,
    account_of,
    resolve_tool_access,
)
from oc8.connections.credential_env import copied_missing, with_login
from oc8.connections.integrations import (
    Integration,
    enabled_tool_pack_connection,
    integration_enabled,
    integration_for_connection,
    named_after_row,
)
from oc8.connections.login import asker_with_own_login, holds_copied_login, offer_problem
from oc8.connections.own_launch import require_own_launch
from oc8.connections.pins import login_unusable
from oc8.connections.tool_connection import tool_connections
from oc8.credentials.registry import CredentialTypeNotFound, get_credential_type
from oc8.credentials.service import missing_required
from oc8.data_rights.decide import OWN_LOGIN_NEEDED, LoginGone
from oc8.data_rights.lost_names import may_be_made
from oc8.data_rights.systems import add_made_by_a_call
from oc8.oauth.errors import OAuthReauthRequired
from oc8.runtime.run_context import merge_context

logger = logging.getLogger(__name__)

#: Told to a bridge when its token is one person's own sign-in (not an app's).
OAUTH_GRANT_ENV: Final = "OC8_OAUTH_GRANT"
OAUTH_ACCOUNT_ENV: Final = "OC8_OAUTH_ACCOUNT"
#: The permissions that person granted, space-separated: a bridge can say
#: "switch this on and connect again" instead of failing at the provider.
OAUTH_SCOPES_ENV: Final = "OC8_OAUTH_SCOPES"
#: Whose account the delegated sign-in is: "person" (one member's own) or
#: "organisation" (an admin signed in for everybody). "As me" tools act only
#: for a person.
OAUTH_OWNER_ENV: Final = "OC8_OAUTH_OWNER"
#: "1" when the person the run acts for is the person whose sign-in it is,
#: else "0" -- e.g. a binding its owner confirmed, serving another member's
#: run. "As me" writes speak as the sign-in's owner, so a bridge sends them
#: only on "1".
OAUTH_ACTING_IS_OWNER_ENV: Final = "OC8_OAUTH_ACTING_IS_OWNER"


#: Every `OC8_OAUTH_*` variable is core's to set: a value stored in a
#: connection's own config (a copied setup, a manifest, an admin's edit) could
#: otherwise pass an app grant off as one person's sign-in.
_CORE_OAUTH_ENV_PREFIX: Final = "OC8_OAUTH_"


def _without_core_oauth_env(cfg: dict[str, Any]) -> dict[str, Any]:
    """`cfg` with every `OC8_OAUTH_*` key dropped from `env` and `secret_env`,
    before core sets its own values."""
    out = dict(cfg)
    for key in ("env", "secret_env"):
        raw = cfg.get(key)
        if isinstance(raw, dict):
            out[key] = {
                k: v for k, v in raw.items() if not str(k).startswith(_CORE_OAUTH_ENV_PREFIX)
            }
    return out


def oauth_owner(conn: m.OAuthConnection) -> Literal["person", "organisation"]:
    """`OAUTH_OWNER_ENV` for a delegated sign-in: one member's own account,
    or the organisation's (an admin signed in for everybody)."""
    return "person" if conn.owner_member_id is not None else "organisation"


def acting_is_owner(access: ToolAccess) -> Literal["1", "0"]:
    """`OAUTH_ACTING_IS_OWNER_ENV`: "1" only when the run acts for a member
    and that member owns the delegated sign-in it uses."""
    owner = access.oauth_connection.owner_member_id if access.oauth_connection else None
    return "1" if owner is not None and access.on_behalf_of == owner else "0"


@dataclass(frozen=True)
class McpLaunchEnv:
    env: dict[str, str]
    #: Whether the session may be kept for later calls of the same identity
    #: and environment. False only for a listing without any account.
    reusable: bool
    #: The right the bridge's account was resolved for (`ToolAccess.right`):
    #: a "read" bridge must refuse every call that needs more.
    right: Literal["read", "modify"] = "modify"
    #: Who the session acts as: part of its pool key, so it is never given
    #: to a call of another person, department or right.
    identity: SessionIdentity = NOBODY


def _cfg(conn: m.McpConnection) -> dict[str, Any]:
    return conn.config if isinstance(conn.config, dict) else {}


def pool_launch(conn: m.McpConnection, launch: McpLaunchEnv) -> dict[str, Any]:
    """The launch keyword arguments every `mcp_pool` entry point takes for
    `conn` started with `launch`: the command (wrapped in its requirements),
    the environment, the transport and everything an HTTP connection sends,
    and whether the session may be kept.

    The one place they are built. The pool keys a session on all of them, so
    a call, a listing, a resource read and a warm-up of one launch must build
    them alike -- one that left out the server's address or headers landed on
    another key and evicted the session the calls were using.

    `concurrent_calls`: how many calls one session may run at once, as the
    capa declares it for this connection (1 when it declares nothing, the
    connection is not a capa's, or it starts another server)."""
    cfg = _cfg(conn)
    env = launch.env
    command, args = wrap_with_requirements(cfg.get("command", ""), cfg.get("args", []), cfg)
    return {
        "command": command,
        "args": args,
        "env": env,
        "transport": conn.transport,
        "server_url": conn.server_url or "",
        "headers": resolve_auth_header(cfg, env),
        "http_tools": list(cfg.get("http_tools", [])),
        "login": resolve_http_login(cfg, env),
        "reusable": launch.reusable,
        "identity": launch.identity,
        "concurrent_calls": _concurrent_calls(conn),
        # For the per-tenant session cap.
        "tenant_id": conn.tenant_id,
    }


def _concurrent_calls(conn: m.McpConnection) -> int:
    """The declared number was checked for the server the capa ships. A row
    with another launch -- one an earlier version shipped, or one set by hand
    -- starts another server, which is given one call at a time."""
    cfg = _cfg(conn)
    declared = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if declared is None:
        return 1
    if conn.transport == declared.transport == "stdio":
        launch = launch_of(declared.config)
        if launch is not None and launch_of(cfg) != launch:
            return 1
    return declared.concurrent_calls


def _without_identity(conn: m.McpConnection) -> dict[str, Any]:
    """The config a bridge that only LISTS tools starts with when the run has
    no account: an allowlist, not a filter. Only the plain `env` the plugin's
    own manifest declares for this connection -- never anything stored on the
    row (a department's login, a secret or OAuth reference, wherever it sits),
    and no `secret_env` at all."""
    cfg = _cfg(conn)
    declared = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    env = dict(declared.config.get("env") or {}) if declared is not None else {}
    return _without_core_oauth_env(
        {"env": {str(k): v for k, v in env.items() if isinstance(v, str)}, "secret_env": {}}
    )


async def require_enabled(db: AsyncSession, conn: m.McpConnection) -> None:
    """Refuse a connectable integration whose plugin is not enabled in this
    tenant -- before any environment is built or any token minted. Disabling
    keeps the plugin's rows (there is no uninstall)."""
    integration = integration_for_connection(conn)
    if integration is not None and not await integration_enabled(db, integration):
        raise ConnectionRequired(integration, "not_configured")


async def require_usable_login(db: AsyncSession, conn: m.McpConnection) -> None:
    """Refuse a row whose own login is gone or a person's own, for a call that
    would use it. A row that names no login is not touched."""
    if await login_unusable(db, conn):
        raise _login_unusable(conn)


def _login_unusable(conn: m.McpConnection) -> ConnectionRequired:
    return ConnectionRequired(
        integration_for_connection(conn) or named_after_row(conn), "login_unusable"
    )


async def _access(
    db: AsyncSession, *, run: m.AgentRun, agent: m.Agent, conn: m.McpConnection, **asked: Any
) -> ToolAccess:
    """`resolve_tool_access`, complete. A row's login that was removed is told
    like any other that cannot be used."""
    try:
        access = await resolve_tool_access(db, run=run, agent=agent, conn=conn, **asked)
    except LoginGone:
        raise _login_unusable(conn) from None
    await _require_complete(db, access, run.tenant_id, conn)
    return access


async def _effective(
    db: AsyncSession, cfg: dict[str, Any], access: ToolAccess, tenant_id: Any
) -> dict[str, Any]:
    cfg = _without_core_oauth_env(cfg)
    if access.kind == "legacy":
        return cfg
    out = dict(cfg)
    env = dict(cfg.get("env") or {})
    secret_env = dict(cfg.get("secret_env") or {})
    if access.kind == "oauth":
        assert access.oauth_connection is not None
        out["oauth_connection_id"] = str(access.oauth_connection.id)
        if access.oauth_connection.grant_type == "authorization_code":
            # One person's own account: the organisation's delegated mailboxes
            # (a service account's identities) do not belong in this bridge.
            secret_env = {
                k: v
                for k, v in secret_env.items()
                if not str(v).startswith(OAUTH_DELEGATED_REF_PREFIX)
            }
            env[OAUTH_GRANT_ENV] = "authorization_code"
            env[OAUTH_ACCOUNT_ENV] = access.oauth_connection.account_label
            env[OAUTH_SCOPES_ENV] = " ".join(access.oauth_connection.scopes or [])
            env[OAUTH_OWNER_ENV] = oauth_owner(access.oauth_connection)
            env[OAUTH_ACTING_IS_OWNER_ENV] = acting_is_owner(access)
    else:
        assert access.credential is not None and access.integration is not None
        cred_type = await get_credential_type(
            db, tenant_id=tenant_id, name=access.credential.credential_type
        )
        # The chosen login replaces the stored identity whole (with_login).
        chosen = with_login(
            {"env": env, "secret_env": secret_env},
            access.credential,
            cred_type,
            access.integration.credential_env_fields,
        )
        env, secret_env = chosen["env"], chosen["secret_env"]
    out["env"] = env
    out["secret_env"] = secret_env
    return out


async def _require_complete(
    db: AsyncSession, access: ToolAccess, tenant_id: Any, conn: m.McpConnection | None = None
) -> None:
    """Refuse a chosen login that leaves a required field empty -- before any
    bridge starts -- naming the fields. A department's own copied login
    (`legacy`, unconsolidated) is checked the same way. A row's own login that
    is gone or a person's own is refused too, a tool pack's or not."""
    integration = access.integration
    if access.kind == "legacy" and conn is not None:
        await require_usable_login(db, conn)
    if (
        access.kind == "legacy"
        and conn is not None
        and integration is not None
        and integration.credential_type
        and holds_copied_login(conn, integration)
    ):
        try:
            copied_type = await get_credential_type(
                db, tenant_id=tenant_id, name=integration.credential_type
            )
        except CredentialTypeNotFound:
            return
        missing = copied_missing(_cfg(conn), copied_type, integration.credential_env_fields)
        if missing:
            raise ConnectionRequired(integration, "incomplete", missing=missing)
        return
    if access.kind != "credential" or access.credential is None or access.integration is None:
        return
    cred = access.credential
    cred_type = await get_credential_type(db, tenant_id=tenant_id, name=cred.credential_type)
    missing = missing_required(cred_type, cred.field_values or {}, cred.secret_refs or {})
    if missing:
        raise ConnectionRequired(access.integration, "incomplete", missing=missing)


#: Run context key: tools a listing skipped for an admin's configuration
#: error (`ConnectionRequired.as_notice`). Non-blocking, unlike
#: `connection_required`; the chat shows it as a quiet line.
TOOL_NOTICES = "tool_notices"


def _notices(context: Any) -> list[dict[str, Any]]:
    raw = context.get(TOOL_NOTICES) if isinstance(context, dict) else None
    return [n for n in raw if isinstance(n, dict)] if isinstance(raw, list) else []


async def record_tool_notice(
    db: AsyncSession,
    run: m.AgentRun,
    exc: ConnectionRequired,
    *,
    tool: str,
    ctx: dict[str, Any] | None = None,
) -> None:
    """Record (once per tool) why a listing skipped `tool`."""
    notice = exc.as_notice(tool)
    current = _notices(run.context)
    if notice in current:
        return
    logger.warning("connection %s is not offered to run %s: %s", tool, run.id, exc.reason)
    notices = [n for n in current if n.get("tool") != tool] + [notice]
    await merge_context(db, run, {TOOL_NOTICES: notices})
    if ctx is not None:
        ctx[TOOL_NOTICES] = [n for n in _notices(ctx) if n.get("tool") != tool] + [notice]


async def clear_tool_notice(
    db: AsyncSession, run: m.AgentRun, tool: str, ctx: dict[str, Any] | None = None
) -> None:
    """The tool works now, or is refused for another reason than a login's
    configuration (blocked): its notice is stale."""
    current = _notices(run.context)
    if any(n.get("tool") == tool for n in current):
        await merge_context(db, run, {TOOL_NOTICES: [n for n in current if n.get("tool") != tool]})
    if ctx is not None and any(n.get("tool") == tool for n in _notices(ctx)):
        ctx[TOOL_NOTICES] = [n for n in _notices(ctx) if n.get("tool") != tool]


async def clear_connection_required(
    db: AsyncSession, run: m.AgentRun, integration: str, ctx: dict[str, Any] | None, *, own: bool
) -> None:
    """This integration works now (the person reconnected): its call to
    action is stale. Another integration's stays, and one that asks for the
    person's own login stays until the launch uses it (`own`)."""

    def _is_ours(context: Any) -> bool:
        cta = context.get("connection_required") if isinstance(context, dict) else None
        return (
            isinstance(cta, dict)
            and cta.get("integration") == integration
            and (own or cta.get("reason") != OWN_LOGIN_NEEDED)
        )

    if _is_ours(run.context):
        await merge_context(db, run, {"connection_required": None})
    if ctx is not None and _is_ours(ctx):
        ctx["connection_required"] = None


def _connection_id(access: ToolAccess, cfg: dict[str, Any]) -> str | None:
    if access.oauth_connection is not None:
        return str(access.oauth_connection.id)
    if access.credential is not None:
        return str(access.credential.id)
    raw = cfg.get("oauth_connection_id")
    return str(raw) if raw else None


async def run_mcp_env(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    conn: m.McpConnection,
    tool: str | None = None,
    listing: bool = False,
    ctx: dict[str, Any] | None = None,
    right: Literal["read", "modify"] | None = None,
    record: bool = True,
    clear: bool = True,
) -> McpLaunchEnv:
    """`tool`: the call this launch serves (audited). `listing`: only listing
    tools -- without a sign-in account the bridge starts without it, so the
    tools stay visible and the first real call explains what is missing; a
    login integration without a usable login starts no bridge: the reason is
    raised (the caller skips the tool) but not recorded on the run -- only an
    actual call asks for a connection. `right`: the right the call needs, when
    `tool` does not say (a core tool reading through the connection). An
    incomplete or ambiguous login at a listing is recorded as a notice
    (`tool_notices`), not a connect prompt. `ctx`: a
    caller's in-request copy of the run context that it writes back whole
    (the isolated-runtime step endpoint); the CTA is merged into it too.
    `record=False`: raise a missing account without putting its call to
    action on the run -- for a session opened before any tool is chosen, so a
    connection the run never uses asks for nothing (E2E N3). `clear=False`:
    leave a stale connect prompt and tool notice on the run -- for that same
    session opened before any tool is chosen: it resolves the read right
    only, so it cannot know a write's prompt is stale, and it must not take
    the run row's lock while it goes on to resolve other connections."""
    cfg = _cfg(conn)
    try:
        await require_enabled(db, conn)
    except ConnectionRequired as exc:
        if not listing and record:
            patch = {"connection_required": exc.as_context()}
            await merge_context(db, run, patch)
            if ctx is not None:
                ctx.update(patch)
        raise
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        await require_usable_login(db, conn)
        env = await resolve_mcp_env(
            db,
            tenant_id=run.tenant_id,
            cfg=_without_core_oauth_env(cfg),
            connection_name=conn.name,
        )
        # No agent, no department, nobody acting: the connection's own account.
        return McpLaunchEnv(env, reusable=True)
    try:
        access = await _access(db, run=run, agent=agent, conn=conn, tool=tool, right=right)
        effective = await _effective(db, cfg, access, run.tenant_id)
        # `resolve_mcp_env` refuses it too; here it is recorded on the run.
        require_own_launch(effective)
    except PermissionError:
        if clear:
            await clear_tool_notice(db, run, conn.name, ctx)
        raise
    except ConnectionRequired as exc:
        if clear and exc.reason == "blocked":
            await clear_tool_notice(db, run, conn.name, ctx)
        if listing and exc.integration.kind == "credential":
            # A login integration's bridge cannot start without its login (it
            # would only report "Connection closed"): the tool is skipped. No
            # connect prompt -- an agent that merely has the tool enabled
            # must not ask for a connection on every run. An admin's
            # configuration error (`is_notice`) is recorded as a quiet notice,
            # so the tool does not vanish without a word.
            if exc.is_notice:
                await record_tool_notice(db, run, exc, tool=conn.name, ctx=ctx)
            raise
        if listing:
            # A sign-in integration's tools stay listed; the first call shows
            # the call to action.
            env = await resolve_mcp_env(
                db,
                tenant_id=run.tenant_id,
                cfg=_without_identity(conn),
                connection_name=conn.name,
            )
            # Single use: see the module docstring.
            return McpLaunchEnv(
                env,
                reusable=False,
                right="read",
                identity=SessionIdentity(None, agent.department_id, "read"),
            )
        if record:
            patch = {"connection_required": exc.as_context()}
            await merge_context(db, run, patch)
            if ctx is not None:
                ctx.update(patch)
        raise
    try:
        # A personal OAuth connection is minted only here, after
        # resolve_tool_access chose it for this run -- never from a stored config.
        env = await resolve_mcp_env(
            db,
            tenant_id=run.tenant_id,
            cfg=effective,
            connection_name=conn.name,
            allow_personal=access.kind == "oauth",
        )
    except OAuthReauthRequired:
        # The refresh failed (get_access_token already marked the row
        # needs_reauth): the person must reconnect -- say so like any other
        # missing account instead of a raw provider error.
        if access.kind != "oauth" or access.integration is None:
            raise
        required = ConnectionRequired(access.integration, "needs_reauth")
        if listing:
            env = await resolve_mcp_env(
                db,
                tenant_id=run.tenant_id,
                cfg=_without_identity(conn),
                connection_name=conn.name,
            )
            # Single use: see the module docstring.
            return McpLaunchEnv(
                env,
                reusable=False,
                right="read",
                identity=SessionIdentity(access.on_behalf_of, agent.department_id, "read"),
            )
        if record:
            patch = {"connection_required": required.as_context()}
            await merge_context(db, run, patch)
            if ctx is not None:
                ctx.update(patch)
        raise required from None
    if clear and not listing:
        name = access.integration.name if access.integration is not None else conn.name
        await clear_connection_required(db, run, name, ctx, own=account_of(access) == "own")
    if clear:
        await clear_tool_notice(db, run, conn.name, ctx)
    if tool is not None:
        await append_event(
            db,
            tenant_id=run.tenant_id,
            actor_type="agent",
            actor_id=run.agent_id,
            category="tool_action",
            action="connection.used",
            resource={
                "tool": tool,
                "connection": conn.name,
                "access": access.kind,
                "connection_id": _connection_id(access, cfg),
                "on_behalf_of": str(access.on_behalf_of) if access.on_behalf_of else None,
                "run_id": str(run.id),
            },
        )
    return McpLaunchEnv(
        env,
        reusable=True,
        right=access.right,
        identity=SessionIdentity(
            on_behalf_of=access.on_behalf_of,
            department_id=agent.department_id,
            right=access.right,
            login=_login_id(access, cfg),
        ),
    )


async def launch_with_login(
    db: AsyncSession,
    *,
    conn: m.McpConnection,
    integration: Integration,
    login: m.Credential | m.OAuthConnection,
) -> McpLaunchEnv:
    """The launch for a read with exactly this login, without a run or an agent:
    for a caller that chose the login itself and has checked whose it is. Raises
    `ConnectionRequired` for a login that is not complete."""
    signed_in = isinstance(login, m.OAuthConnection)
    access = ToolAccess(
        kind="oauth" if signed_in else "credential",
        integration=integration,
        on_behalf_of=login.owner_member_id,
        oauth_connection=login if isinstance(login, m.OAuthConnection) else None,
        credential=login if isinstance(login, m.Credential) else None,
        right="read",
    )
    await _require_complete(db, access, conn.tenant_id, conn)
    env = await resolve_mcp_env(
        db,
        tenant_id=conn.tenant_id,
        cfg=await _effective(db, _cfg(conn), access, conn.tenant_id),
        connection_name=conn.name,
        allow_personal=signed_in,
    )
    return McpLaunchEnv(
        env,
        reusable=True,
        right="read",
        identity=SessionIdentity(on_behalf_of=login.owner_member_id, right="read", login=login.id),
    )


def _login_id(access: ToolAccess, cfg: dict[str, Any]) -> uuid.UUID | None:
    """The saved login or OAuth connection the launch was resolved from
    (`_connection_id`), so deleting it closes the sessions it started."""
    raw = _connection_id(access, cfg)
    try:
        return uuid.UUID(raw) if raw else None
    except ValueError:
        return None


async def login_now(
    db: AsyncSession, *, run: m.AgentRun, agent: m.Agent, conn: m.McpConnection, tool: str
) -> uuid.UUID | None:
    """The login a session for this call would be started with now
    (`SessionIdentity.login`), without starting one or minting a token.
    Raises `ConnectionRequired` when there is none."""
    access = await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool=tool)
    return _login_id(access, _cfg(conn))


async def listing_notice(
    db: AsyncSession, *, run: m.AgentRun, conn: m.McpConnection
) -> ConnectionRequired | None:
    """The configuration notice a listing of `conn` would record (an
    incomplete or ambiguous login, one that is gone or a person's own, a capa
    that needs its update), recorded now -- without starting a bridge or
    minting a token. None when the login resolves, or when what is missing is
    nobody's configuration error (no login at all)."""
    integration = integration_for_connection(conn)
    if integration is not None and integration.kind != "credential":
        return None
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return None
    try:
        await require_enabled(db, conn)
        access = await _access(db, run=run, agent=agent, conn=conn)
        require_own_launch(await _effective(db, _cfg(conn), access, run.tenant_id))
    except ConnectionRequired as exc:
        if exc.is_notice:
            await record_tool_notice(db, run, exc, tool=conn.name)
            return exc
        if exc.reason == "blocked":
            await clear_tool_notice(db, run, conn.name)
    except PermissionError:
        # Not usable by the person the run acts for: nobody's configuration error.
        await clear_tool_notice(db, run, conn.name)
    return None


async def integration_connections(
    db: AsyncSession,
    *,
    agent: m.Agent,
    policies: Mapping[str, ToolPolicy],
    have: set[str],
    run: m.AgentRun | None = None,
) -> list[m.McpConnection]:
    """The connection of each enabled tool the run has no system for yet --
    when it can act at all: an OAuth integration (user mode), a tool with an
    access row (the agent's explicit choice), or a login type for which a
    login resolves (`connections.login.offer_problem`: the person's own in a
    live chat, one enabled for the agent's department, the organisation's
    single one). Several logins and none chosen (`ambiguous`) still joins:
    its listing records the notice naming it (`tool_notices`) instead of the
    tool vanishing. The frame and narrowing (`policies`) stay the ceiling:
    they, not the row's department, decide whether the agent reaches the tool.

    Which row carries the server config: the tool's one row
    (`tool_connection`; the agent's own department's while unconsolidated),
    else one materialised now from the enabled plugin's manifest. Another
    department's row is never used: it carries that department's identity."""
    wanted = sorted(key for key, policy in policies.items() if policy.enabled and key not in have)
    if not wanted:
        return []
    found = {
        conn.name: conn
        for conn in await tool_connections(
            db, names=wanted, department_id=agent.department_id, connected_only=False
        )
    }
    access_keys = set(
        (
            await db.execute(
                select(m.AgentToolAccess.tool_key).where(m.AgentToolAccess.agent_id == agent.id)
            )
        )
        .scalars()
        .all()
    )
    live_member = await asker_with_own_login(db, run)
    out: list[m.McpConnection] = []
    for name in wanted:
        conn = found.get(name)
        template = None
        if conn is not None:
            integration = integration_for_connection(conn)
        else:
            template = await enabled_tool_pack_connection(db, name)
            integration = template[2] if template is not None else None
        if integration is None:
            continue
        if conn is None:
            assert template is not None
            manifest, pack_conn, _ = template
            candidate = await tool_pack_row(
                db, tenant_id=agent.tenant_id, manifest=manifest, conn=pack_conn
            )
        else:
            candidate = conn
        # The builder and the Copilot offer exactly what passes here
        # (connections.usable).
        if name not in access_keys and integration.kind != "oauth":
            problem = await offer_problem(
                db,
                integration=integration,
                conn=candidate,
                department_ids=[agent.department_id] if agent.department_id else [],
                live_member_id=live_member,
                agent=agent,
            )
            if problem is not None and not problem.is_notice:
                continue
        if template is not None:
            if not await may_be_made(db, candidate, template[0].model_dump(mode="json")):
                continue
            await add_made_by_a_call(db, candidate)
        out.append(candidate)
    return out
