"""Shared FastAPI dependencies: authentication and RLS-bound DB sessions."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.auth import Principal, get_identity_provider
from oc8.auth.provider import InvalidToken, with_start
from oc8.authz.authority import Authority, authority_for_principal
from oc8.authz.flow_access import (
    FLOW_MANAGE,
    FLOW_VIEW,
    may_manage_flow_anywhere,
    may_view_flows_anywhere,
)
from oc8.authz.last_seen import expect_visit, store_visit
from oc8.authz.permissions import AGENT, ALL_PERMISSIONS, MANAGE, perm
from oc8.authz.scope import DepartmentScope, HumanActor, holds_in_department, scope_for_principal
from oc8.authz.sign_in import admit
from oc8.boards.repo import has_direct_share
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.departments.repo import department_kind, personal_content_hidden
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.runtime.person_mark import set_run

logger = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=True)


async def get_principal(
    creds: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)],
) -> Principal:
    try:
        principal = get_identity_provider().verify(creds.credentials)
    except InvalidToken as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    set_run(_run_of(principal))
    return with_start(principal, creds.credentials)


def _run_of(principal: Principal) -> uuid.UUID | None:
    """The run an agent's token is for."""
    scopes = principal.scopes if principal.kind == "agent" else []
    named = (scope.removeprefix("run:") for scope in scopes if scope.startswith("run:"))
    return next(filter(None, map(uuid_or_none, named)), None)


async def _admit(db: AsyncSession, principal: Principal) -> None:
    try:
        await admit(db, principal)
    except SQLAlchemyError:
        logger.exception("could not tell whether the caller's sign-in is over")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="authorization is temporarily unavailable",
        ) from None


async def get_db(
    principal: Annotated[Principal, Depends(get_principal)],
) -> AsyncIterator[AsyncSession]:
    async with tenant_session(principal.tenant_id) as session:
        await _admit(session, principal)
        expect_visit(session)
        try:
            yield session
        except Exception:
            # What the request wrote is undone; that they were here, and with which role, is not.
            await session.rollback()
            await store_visit(session, principal.tenant_id)
            raise
    await store_visit(session, principal.tenant_id)


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]
DbSession = Annotated[AsyncSession, Depends(get_db)]


def _bearer_token(request: Request) -> str | None:
    """Pull the bearer token off the raw header, parsed EXACTLY the way
    `HTTPBearer` parses it -- via FastAPI's own `get_authorization_scheme_param`,
    which strips whitespace around the token.

    Shared by every router-level guard in this module that has to read the
    header directly (before FastAPI has resolved a route and before
    `HTTPBearer` has run). A hand-rolled `header.partition(" ")` does NOT
    strip that whitespace: `Authorization: Bearer  <token>` (two spaces)
    would hand a hand-rolled parser a leading-space-corrupted token, which
    fails `IdentityProvider.verify()` -- and a guard that treats a failed
    `verify()` as "not a token I recognize, let it through" then FAILS OPEN,
    while the identical request, parsed correctly by `HTTPBearer` a few lines
    later in the real dependency chain, verifies fine and comes out fully
    authenticated. Two spaces must never be a bypass.
    """
    scheme, token = get_authorization_scheme_param(request.headers.get("authorization"))
    if scheme.lower() != "bearer" or not token:
        return None
    return token


async def deny_agent_principals(request: Request) -> None:
    """Refuse a `kind=agent` token on the operator API.

    An agent token is minted for a container and travels INTO it, so it must
    reach exactly three surfaces: the LLM gateway, the tool gateway, and the
    internal agent API the reference shell drives. Each of those checks the
    token's `run:<id>` scope itself. NOTHING else did -- every other route
    treated an agent token as an ordinary tenant principal.

    That was reachable, not theoretical: the token handed to a nanoclaw container
    approved that container's OWN pending >3000 EUR approval with 200 OK, and the
    audit event recorded it as an operator's decision (verified against the
    running stack 2026-07-27). The container has a shell and can reach the
    backend, so a prompt injection in a CRM record was enough to lift the gate the
    whole approval design exists to hold.

    Applied at the router, not per endpoint: a hole that has to be remembered on
    every new route is a hole that comes back.

    Reads the header itself rather than depending on `CurrentPrincipal`, because
    a dependency that RESOLVES a principal also REQUIRES one -- and several routes
    under this prefix are deliberately unauthenticated (`/auth/config`, the signed
    GitHub webhook, the OAuth callback a browser is redirected to). This only ever
    subtracts: no token and an unreadable token both fall through untouched, to be
    handled by whatever the route already does.
    """
    token = _bearer_token(request)
    if token is None:
        return
    try:
        principal = get_identity_provider().verify(token)
    except InvalidToken:
        return
    if principal.kind == "agent":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="an agent token may not use the operator API",
        )


#: Paths a `totp:enroll`-scoped token IS allowed to reach. Exact-string set
#: (NOT a path-prefix match): this dependency runs before FastAPI has
#: resolved which route matched, the same constraint `deny_agent_principals`
#: is already written against.
_TOTP_ENROLL_ALLOWED_PATHS = {
    "/api/v1/auth/totp/enroll",
    "/api/v1/auth/totp/confirm",
    "/api/v1/auth/two-factor/email/enroll",
    "/api/v1/auth/two-factor/email/confirm",
    "/api/v1/auth/two-factor/passkey/register/options",
    "/api/v1/auth/two-factor/passkey/register/verify",
}

#: Paths a `totp:challenge`-scoped token IS allowed to reach. Deliberately a
#: SEPARATE, narrower set from `_TOTP_ENROLL_ALLOWED_PATHS`: a challenge token
#: proves a password only -- no second factor presented yet -- so it must be
#: confined to the ONE route that completes the challenge. It must NOT be
#: able to reach `/enroll`/`/confirm`: a password-only attacker holding a
#: victim's challenge token could otherwise try to register their OWN
#: authenticator on the victim's account. (A DB `UNIQUE` constraint on
#: `member_id` happens to turn that attempt into a 500 today rather than a
#: silent takeover, but that is incidental, not the intended defense --
#: this allowlist is.)
_TOTP_CHALLENGE_ALLOWED_PATHS = {
    # A TOTP code or a backup code, whatever the member's method.
    "/api/v1/auth/totp/verify",
    # A code by email: ask for one, then answer it. `send` only ever mails the
    # member's own sign-in address, so a password-only caller learns nothing.
    "/api/v1/auth/two-factor/email/send",
    "/api/v1/auth/two-factor/email/verify",
    # A passkey: ask for a challenge, then answer it. The options name only
    # the member's own credential ids, which the passkey alone can answer for.
    "/api/v1/auth/two-factor/passkey/authenticate/options",
    "/api/v1/auth/two-factor/passkey/authenticate/verify",
}


async def deny_totp_pending_principals(request: Request) -> None:
    """Refuse a narrow enrollment/challenge token everywhere except its own
    TOTP routes (standalone 2FA design).

    `POST /auth/login`'s outcome 2/3 (grace expired, or a challenge is
    required) mints a token carrying `scopes=["totp:enroll"]` or
    `["totp:challenge"]` instead of a real session -- deliberately still a
    normal, verifiable bearer token (so it round-trips through
    `IdentityProvider.mint()`/`verify()` unchanged), but one that must be
    structurally incapable of reaching anything but the routes that complete
    ITS OWN step: an enrollment token may only reach `/enroll` and `/confirm`,
    a challenge token may only reach `/verify` -- never the other's routes,
    because an enrollment token that could also reach `/verify` (or vice
    versa) would let a caller who has only proven ONE of "knows the password"
    / "has a TOTP secret to enroll" pass itself off as the other. Mirrors
    `deny_agent_principals` exactly: reads the bearer token directly (this
    dependency runs BEFORE FastAPI has resolved a route, so it cannot depend
    on `CurrentPrincipal`, which both resolves AND requires a principal),
    applied once at the router mount rather than per-endpoint so a new route
    can't forget it.
    """
    token = _bearer_token(request)
    if token is None:
        return
    try:
        principal = get_identity_provider().verify(token)
    except InvalidToken:
        return
    path = request.url.path
    if "totp:enroll" in principal.scopes:
        if path in _TOTP_ENROLL_ALLOWED_PATHS:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="this token only completes TOTP enrollment",
        )
    if "totp:challenge" in principal.scopes:
        if path in _TOTP_CHALLENGE_ALLOWED_PATHS:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="this token only completes a login challenge",
        )


def require_role(*roles: str) -> Callable[[Principal], Awaitable[Principal]]:
    """Deprecated: name a PERMISSION, not a role (see `require_permission`).

    Kept because it still guards routes that have not been converted, and
    removing it before they are would silently open them.
    """

    async def _dep(principal: CurrentPrincipal) -> Principal:
        if roles and principal.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires one of roles: {', '.join(roles)}",
            )
        return principal

    return _dep


async def _authority(request: Request, db: AsyncSession, principal: Principal) -> Authority:
    """The caller's resolved authority, or a 503.

    Not a 403. A gate that answers "you may not" when what actually happened is
    "the database did not answer" is the failure `authz/permissions.py`'s
    doctrine is written against: it locks every operator out during a blip, and
    it does it with the same status code a genuine refusal uses, so the screen
    tells them to ask an administrator for a permission they already hold.

    503 also stops this masking a schema fault quietly: a missing column would
    make EVERY gated route answer 503, which is loud, whereas 403 would read as
    "somebody changed the permissions" and be chased for a day.
    """
    try:
        return await authority_for_principal(request, db, principal)
    except SQLAlchemyError:
        logger.exception("could not resolve the caller's authority")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="authorization is temporarily unavailable",
        ) from None


def require_permission(permission: str) -> Callable[..., Awaitable[Principal]]:
    """Gate a route on what the caller may DO, rather than on what it is called.

    Naming the permission instead of the roles is what makes a new role possible
    without editing every route, and what stops a route admitting a role by
    accident -- `require_role("org_admin", "member")` guarded one endpoint with a
    role name that is issued to nobody and is not in `BUILTIN_ROLES`, so an
    ordinary operator was refused there while the code read as if two roles were
    welcome. Nothing in a role list is checkable; a permission is.

    An unknown permission string raises at IMPORT time rather than at request
    time. A typo would otherwise produce a route that admits nobody -- including
    `org_admin`, who holds every permission that exists -- and that failure looks
    exactly like a deliberate lockout.

    **What the caller holds is now RESOLVED rather than read off the token.**
    `role_has(principal.role, permission)` answers "what does this role NAME
    grant", which is the wrong question the moment an administrator can assign a
    tenant-defined role: `org_member.role_id` is an override, and a gate that
    keeps asking the code table is a gate no demotion reaches. The two other
    things about the line are unchanged -- one permission, no resource, tenant-
    wide -- which is precisely why every `:manage` permission is refused to a
    tenant-defined role (`NEVER_DELEGATABLE`, decision C).

    `request` and `db` are the only additions to the signature, and they cost
    nothing measurable: all 110 permission-gated routes already resolve `get_db`,
    so this opens no session anywhere -- it runs on the connection and inside the
    transaction the route already has. `authority_for_principal` memoises on
    `request.state`, so a route carrying this gate and `require_departmental`
    pays for one lookup rather than two.

    **One statement, and two for a caller with an assignment.** That is the
    measured number rather than the hoped-for one:
    `test_the_gate_costs_one_statement_and_an_assignment_costs_two` counts EVERY
    statement the resolver issues, not the ones that mention a particular table.
    An earlier version of that test filtered on `"org_member"` and so reported
    one while three were running -- a three-table LEFT JOIN over the seat tables
    among them, filling a field no module read.

    `_dep.__qualname__` still contains `require_permission`, which is what
    `test_every_route_is_governed._guards` reads, and the closure still holds the
    permission string for `_closed_over_permission`.
    """
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission {permission!r}; add it to oc8.authz.permissions")

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> Principal:
        authority = await _authority(request, db, principal)
        if permission not in authority.tenant_wide:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {permission}",
            )
        return principal

    return _dep


async def holds(request: Request, db: AsyncSession, principal: Principal, permission: str) -> bool:
    """What `require_permission` asks, for a route that is open without it and tells less."""
    return permission in (await _authority(request, db, principal)).tenant_wide


async def holds_or_heads(
    request: Request, db: AsyncSession, principal: Principal, permission: str
) -> bool:
    """What `require_permission_or_heading` asks. Raises `PermissionError` for who is no
    person."""
    if permission in (await _authority(request, db, principal)).tenant_wide:
        return True
    _, scope = await scope_for_principal(db, principal)
    return scope.heads_a_department


async def actor_with(
    request: Request, db: AsyncSession, principal: Principal, permission: str
) -> HumanActor | None:
    """The caller as the person `require_departmental(permission)` would admit, for a route
    that is open to others too and shows them less. None: they would be refused."""
    try:
        member, scope = await scope_for_principal(db, principal)
    except PermissionError:
        return None
    held = permission in (await _authority(request, db, principal)).tenant_wide
    if member is None or not (held or scope.holds_anywhere(permission)):
        return None
    return HumanActor(principal=principal, member=member, scope=scope)


def require_permission_or_heading(permission: str) -> Callable[..., Awaitable[Principal]]:
    """Admit a caller who holds `permission` tenant-wide, or who by a seat heads a
    department (`DepartmentScope.heads_a_department`).

    For what is one thing for the whole organisation, so that no department can narrow
    it, and what the heads of departments may do all the same: a correction of the
    world map. `permission` joins no seat by that (`SEAT_PERMISSIONS` stays closed): a
    seat opens this door and no other. The route has to check what the caller sees."""
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission {permission!r}; add it to oc8.authz.permissions")

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> Principal:
        try:
            admitted = await holds_or_heads(request, db, principal, permission)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        if not admitted:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {permission}",
            )
        return principal

    return _dep


def require_departmental(
    permission: str,
    *,
    or_tenant_wide: str | tuple[str, ...] | None = None,
    or_board_share: bool = False,
) -> Callable[..., Awaitable[HumanActor]]:
    """Admit a caller who holds `permission` tenant-wide OR in at least one seat
    OR (when given) `or_tenant_wide` tenant-wide.

    The workspace's door, and deliberately a SECOND gate rather than a widening
    of `require_permission`: only the routes that can be reached from a seat go
    looking for one, and the other 110 never load a seat they have no use for.

    `or_tenant_wide` (one permission, or several of which any will do) serves
    routes that resolve a `HumanActor` for its `member`/`scope` and decide by
    OWNERSHIP behind this gate: `chat.py`'s session routes, reached by a caller
    who holds no `agent:view` seat anywhere as long as they hold `copilot:use`
    tenant-wide (see `_assistant_visible`), and the file routes. The closure
    holds it as a tuple, never as a string:
    `test_every_route_is_governed._closed_over_permission` returns the FIRST
    string-valued freevar cell it finds, and Python does not guarantee freevar
    cell order matches declaration order -- a second string could
    nondeterministically be picked up instead of `permission`, silently
    mislabelling which permission a route is pinned on.

    `or_board_share` exists for the data-board read routes (`api/v1/boards.py`):
    it also admits a member to whom a board is shared BY NAME, though they hold no
    seat at all. That is the narrowest widening that lets such a person read the
    one board a share grants -- a department share needs a live seat, which
    already admits -- and the routes behind it still narrow every row through
    `boards.repo` with the member's id, so it opens nothing else.

    Both gates now read the same `Authority`, once per request, memoised -- so
    the difference between them is what they do with it and not where they
    read it from.

    What it yields is the resolved `HumanActor`, and what it does NOT do is
    narrow anything. The row narrowing belongs to `approvals/repo.py` and
    `decide_approval`, because a gate can only answer "at all" -- it runs
    before any row is loaded and has no department to check against.

    Do NOT commit in here. `scope_for_principal` does not, on purpose: a
    commit inside `tenant_session` unbinds `app.tenant_id` for the rest of the
    request, and the whole route body after this dependency would then
    silently see no rows at all rather than fail.
    """
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission {permission!r}; add it to oc8.authz.permissions")
    alternatives = (or_tenant_wide,) if isinstance(or_tenant_wide, str) else or_tenant_wide or ()
    for other in alternatives:
        if other not in ALL_PERMISSIONS:
            raise ValueError(f"unknown permission {other!r}; add it to oc8.authz.permissions")

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> HumanActor:
        try:
            # `upsert=True`: the first workspace request is what mints the person,
            # which is what keeps `approval_request.decided_by` from being NULL
            # and what lets `POST /members` offer subjects the system has actually
            # seen instead of asking an admin to type an id by hand.
            member, scope = await scope_for_principal(db, principal, upsert=True)
        except PermissionError as exc:
            # A non-operator principal (a plugin token; an agent token is already
            # refused at the router by `deny_agent_principals`). Translated into
            # a 403 rather than allowed to escape as a 500: an authorization
            # refusal that pages somebody at 03:00 gets muted, and a muted refusal
            # gets loosened.
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

        authority = await _authority(request, db, principal)
        admitted = (
            permission in authority.tenant_wide
            or scope.holds_anywhere(permission)
            or not authority.tenant_wide.isdisjoint(alternatives)
        )
        if not admitted and or_board_share and member is not None:
            admitted = await has_direct_share(db, member.id)
        if not admitted:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {permission}",
            )
        if member is None:  # pragma: no cover - `upsert=True` raises instead
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {permission}",
            )
        return HumanActor(principal=principal, member=member, scope=scope)

    return _dep


def require_agent_write() -> Callable[..., Awaitable[HumanActor]]:
    """The coarse door for `agent:manage`-parity write routes. Decision 1
    originally named exactly six: `POST /agents` plus five `agents_write.py`
    mutations (lifecycle, narrowing, runtime, model-config, skills) --
    `test_every_route_is_governed.py::_AGENT_WRITE_ROUTES` still pins that
    original six by name. Every genuine mutation added to `agents_write.py`
    since (instructions, memory delete, agent delete/restore, and Task 11's
    `upload_instruction_file`) sits behind this same door too, just outside
    that pinned set -- so "six" names decision 1's original list, not the
    door's current total traffic. The sibling GET, `list_instruction_files`,
    is a plain read and does NOT sit behind this door: it lives in
    `agents.py` behind `require_departmental(perm(AGENT, VIEW))` instead --
    see that function's own docstring, and `files.py`'s `_owned_attachment`
    for why a list read must not be gated more strictly than downloading or
    deleting one of the same files by id already is.

    Admits a caller who may write SOME agent SOMEWHERE -- tenant-wide
    `agent:manage`, or a live seat whose `agent_manage` column is TRUE in at
    least one department. Narrows nothing: which department is not yet known
    at the door (a `POST /agents` body has not been parsed, an `agent_id` in
    the path has not been loaded), so this can only ask "at all", the same
    shape as `require_departmental`. The per-resource narrow is
    `authorize_agent_write`, called from inside the route body once the target
    department is known.

    Deliberately its own gate and not `require_departmental(perm(AGENT,
    MANAGE))`: that call would raise at import (`agent:manage` is not, and
    must never become, a member of `SEAT_PERMISSIONS` -- decision 2). Neither
    this function nor `authorize_agent_write` takes a permission-string
    argument anywhere in its signature or its body, which is what makes
    `agent:manage` structurally -- not just conventionally -- unreachable
    through the tenant-defined-role catalogue: there is no `perm()` call here
    for a role-builder's validation to find.
    """

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> HumanActor:
        try:
            # `upsert=True`, same reasoning as `require_departmental`: the first
            # request through this door is what mints the person, and a write
            # route is exactly the kind of request `decided_by`/`granted_by`
            # style attribution must never see as NULL.
            member, scope = await scope_for_principal(db, principal, upsert=True)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

        authority = await _authority(request, db, principal)
        tenant_wide = perm(AGENT, MANAGE) in authority.tenant_wide
        if not (tenant_wide or scope.agent_manage_departments) or member is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {perm(AGENT, MANAGE)}",
            )
        return HumanActor(principal=principal, member=member, scope=scope)

    return _dep


def require_flow_write() -> Callable[..., Awaitable[HumanActor]]:
    """The coarse door for flow-management routes: admits a caller who may
    manage SOME flow SOMEWHERE -- tenant-wide `flow:manage`, or a live seat
    whose `flow_manage` toggle is on in at least one department
    (`oc8.authz.flow_access.may_manage_flow_anywhere`). Narrows nothing: the
    owning department is known only once the spec is parsed or the flow is
    loaded, so the route body asks `may_manage_flow` for it.

    `require_agent_write`'s shape and reasoning: not
    `require_departmental(perm(FLOW, MANAGE))`, because `flow:manage` is not,
    and must not become, a seat permission (decision C) -- and no permission
    string is closed over here for a role builder to target.
    """

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> HumanActor:
        try:
            member, scope = await scope_for_principal(db, principal, upsert=True)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

        authority = await _authority(request, db, principal)
        if not may_manage_flow_anywhere(authority, scope) or member is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {FLOW_MANAGE}",
            )
        return HumanActor(principal=principal, member=member, scope=scope)

    return _dep


def require_flow_read() -> Callable[..., Awaitable[HumanActor]]:
    """The coarse door for the flow read routes (list, runs, a stage's table):
    admits a caller who may see SOME flow -- `flow:view` held tenant-wide, or
    a live seat in any department, since every seat sees the flows its
    departments own (`oc8.authz.flow_access.may_view_flows_anywhere`).
    Narrows nothing: the route body filters each flow and run to the ones
    `may_view_flow` admits, by their owning department.

    Its own gate and not `require_departmental(perm(FLOW, VIEW))`: a seat's
    right to see its flows is the seat itself, not a permission string in
    `SEAT_PERMISSIONS`, so the seat vocabulary stays as it is."""

    async def _dep(request: Request, principal: CurrentPrincipal, db: DbSession) -> HumanActor:
        try:
            member, scope = await scope_for_principal(db, principal, upsert=True)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

        authority = await _authority(request, db, principal)
        if not may_view_flows_anywhere(authority, scope) or member is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires permission: {FLOW_VIEW}",
            )
        return HumanActor(principal=principal, member=member, scope=scope)

    return _dep


def agent_write_allowed(
    *, kind: str, department_id: uuid.UUID, scope: DepartmentScope, authority: Authority
) -> bool:
    """Whether a caller with `scope` and `authority` may write an agent in
    `department_id` (of `kind`): the predicate `authorize_agent_write`
    enforces, for a reader that only shows whether editing is possible
    (`mayEdit`).

    A personal department's agents answer to its owner alone: the only seat
    there is the owner's (`grant_seat` refuses any other), and no
    tenant-wide `agent:manage` reaches past it -- administrators govern the
    department (frame, budget, archive), never its agents."""
    if kind == DEPARTMENT_KIND_PERSONAL:
        return not personal_content_hidden(kind=kind, department_id=department_id, scope=scope)
    if perm(AGENT, MANAGE) in authority.tenant_wide:
        return True
    return department_id in scope.agent_manage_departments


async def authorize_agent_write(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    department_id: uuid.UUID,
    *,
    not_found: HTTPException,
) -> None:
    """The per-resource narrow: may `actor` write an agent in `department_id`?

    **MUST be the first statement in the route body after `department_id`
    becomes knowable -- strictly BEFORE any frame-derived computation**
    (`narrowing_within_frame`, `missing_skill_requirements`, or anything else
    that reads the department's tool frame). This is the single most severe
    finding across all three source designs' reviews: a wrong-department
    toggle holder who reaches a 422 before the refusal fires can reconstruct
    that department's entire tool frame, one crafted request's violation list
    at a time. Calling this late trusts every future call site to remember an
    ordering rule; calling it first removes the rule from the set of things a
    call site can get wrong.

    `not_found` is the route's OWN existing not-found exception -- same status,
    same text as a genuinely missing resource -- never invented fresh here, so
    a foreign-department refusal is byte-identical to a truly nonexistent id
    and neither confirms a resource's existence to a caller who cannot reach
    it nor invites a route-specific 403/404 drift between call sites.
    """
    kind = await department_kind(
        db, tenant_id=actor.principal.tenant_id, department_id=department_id
    )
    authority = await _authority(request, db, actor.principal)
    if agent_write_allowed(
        kind=kind or "", department_id=department_id, scope=actor.scope, authority=authority
    ):
        return
    # Refused as not found where the caller may not see the department, or
    # where it is somebody's personal one: the refusal confirms nothing.
    if kind == DEPARTMENT_KIND_PERSONAL or department_id not in actor.scope.viewable:
        raise not_found
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"requires {perm(AGENT, MANAGE)} in this department",
    )


async def authorize_in_department(
    request: Request,
    db: AsyncSession,
    principal: Principal,
    permission: str,
    department_id: uuid.UUID | None,
    *,
    not_found: HTTPException,
    scope: DepartmentScope | None = None,
) -> None:
    """The per-resource narrow for a `require_departmental(permission)` door
    that may have admitted the caller on the owner's seat of a personal
    department (`DepartmentScope.holds_anywhere`): does the caller hold
    `permission` for THIS resource's department (`holds_in_department`)?

    Held tenant-wide: passes, exactly as the door alone answered before. Held
    by the owner's seat in this personal department: passes. Otherwise refused
    -- a 403 naming the permission where the caller may see the department,
    and the route's own `not_found` where they may not, so an id never
    confirms that something exists in a department the caller cannot see (the
    same split `authorize_agent_write` makes).

    Call it once the department is known and before anything of the resource
    is read. `scope` is the caller's when the route already resolved one (a
    `HumanActor`); otherwise it is resolved here.
    """
    authority = await _authority(request, db, principal)
    if permission in authority.tenant_wide:
        return
    if scope is None:
        try:
            _member, scope = await scope_for_principal(db, principal)
        except PermissionError:
            raise not_found from None
    if holds_in_department(authority, scope, permission, department_id):
        return
    if department_id is not None and department_id in scope.viewable:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"requires permission: {permission}",
        )
    raise not_found


async def refuse_personal_agent_content(
    db: AsyncSession,
    principal: Principal,
    department_id: uuid.UUID | None,
    *,
    not_found: HTTPException,
) -> None:
    """Refuse anybody but the owner's seat an agent of a personal department,
    as the route's own `not_found` (`departments.repo.personal_content_hidden`).
    For a route that loads the agent behind a plain permission rather than a
    `HumanActor` (an agent's triggers, a skill unassignment) and so has no
    scope of its own yet. Any other department passes untouched.

    Reads and writes share it: the content of a personal agent and the right
    to change it belong to the same seat."""
    if department_id is None:
        return
    kind = await department_kind(db, tenant_id=principal.tenant_id, department_id=department_id)
    if kind != DEPARTMENT_KIND_PERSONAL:
        return
    try:
        _member, scope = await scope_for_principal(db, principal)
    except PermissionError:
        raise not_found from None
    if personal_content_hidden(kind=kind, department_id=department_id, scope=scope):
        raise not_found


async def refuse_personal_agent_write(
    db: AsyncSession,
    principal: Principal,
    department_id: uuid.UUID | None,
    *,
    not_found: HTTPException,
) -> None:
    """The personal-department half of `authorize_agent_write`, for the few
    routes that write an agent behind a plain permission instead of that door
    (an agent's triggers, a skill unassignment). In a personal department
    only the owner's seat may write; anybody else gets the route's own
    `not_found`. Any other department passes untouched."""
    await refuse_personal_agent_content(db, principal, department_id, not_found=not_found)


def _ip(raw: str) -> IPv4Address | IPv6Address | None:
    try:
        found = ip_address(raw.strip())
    except ValueError:
        return None
    if isinstance(found, IPv6Address) and found.ipv4_mapped is not None:
        return found.ipv4_mapped
    return found


def _rate_key(found: IPv4Address | IPv6Address) -> str:
    """One bucket per IPv4 address, one per IPv6 /64: a single host is
    usually handed a whole /64 and can pick any address in it."""
    if isinstance(found, IPv6Address):
        return str(ip_network(f"{found}/64", strict=False))
    return str(found)


#: Whether `client_address` has said that a proxy forwards to an
#: installation that believes none; said once per process.
_warned_untrusted_forwarding = False


def client_address(request: Request) -> str:
    """Who made the request, as a rate-limit bucket: an IPv4 address or an
    IPv6 /64. Never used for authentication.

    `X-Forwarded-For` is believed only when the socket peer is one of the
    `trusted_proxies` (empty by default: nobody). Then the header is read
    from the right, where the proxies append: the nearest proxy is the peer
    itself, so `trusted_proxy_hops - 1` more entries are the other trusted
    proxies' and are skipped, and so is any further entry that is itself a
    trusted proxy. The first entry left is the client; everything to its
    left the client may have written and is ignored. A peer that is not
    trusted, or a header that names nothing usable, is answered with the
    peer."""
    settings = get_settings()
    peer = _ip(request.client.host) if request.client is not None else None
    if peer is None:
        return "unknown"
    trusted = settings.trusted_proxy_networks
    if not trusted and "x-forwarded-for" in request.headers:
        global _warned_untrusted_forwarding
        if not _warned_untrusted_forwarding:
            _warned_untrusted_forwarding = True
            logger.warning(
                "behind a proxy but trusted_proxies is empty: all callers share one "
                "rate-limit bucket (set OC8_TRUSTED_PROXIES, see docs/DEPLOY.md)"
            )
    if not trusted or not any(peer in network for network in trusted):
        return _rate_key(peer)
    # Every header line, in order: a proxy may append a line of its own
    # rather than extend the one it received.
    lines = request.headers.getlist("x-forwarded-for")
    entries = [e for line in lines for e in line.split(",") if e.strip()]
    if not entries:
        return _rate_key(peer)
    skip = max(settings.trusted_proxy_hops, 1) - 1
    chain = entries[: len(entries) - skip] if skip < len(entries) else entries[:1]
    for raw in reversed(chain):
        found = _ip(raw)
        if found is None:
            return _rate_key(peer)  # garbage where the client should be
        if not any(found in network for network in trusted):
            return _rate_key(found)
    found = _ip(chain[0])
    return _rate_key(found) if found is not None else _rate_key(peer)


def unguarded(reason: str) -> Callable[[], None]:
    """Mark a route that deliberately carries no operator permission.

    Not decoration: `test_every_route_is_governed` treats an unmarked route
    without a permission as a defect, so this is the only way to leave one
    open -- and it costs a sentence saying why. The routes that legitimately
    qualify are authenticated by something OTHER than an operator's role: a
    webhook signature, an OAuth state parameter, a run-scoped agent token, or
    nothing at all because they exist to be reachable before login.
    """

    def _dep() -> None:
        return None

    _dep.__doc__ = reason
    _dep.oc8_unguarded_reason = reason  # type: ignore[attr-defined]
    return _dep


def require_scope(*scopes: str) -> Callable[[Principal], Awaitable[Principal]]:
    """Admits a ``kind=="plugin"`` principal that holds every scope; 403 for
    everybody else.

    A person or an agent carries no scopes, so there is nothing here that
    could check them: a route behind this gate is a plugin's alone, never one
    anybody's token of the tenant opens.
    """

    async def _dep(principal: CurrentPrincipal) -> Principal:
        if principal.kind != "plugin":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "for plugins only")
        missing = [s for s in scopes if s not in principal.scopes]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"missing scopes: {', '.join(missing)}",
            )
        return principal

    return _dep
