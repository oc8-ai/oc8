"""Approval channels over HTTP (§5.6): bind an account, and hear back from one.

Two kinds of route with opposite trust, deliberately in one file so the
difference is impossible to miss.

The `/channels/...` routes below the router are ordinary authenticated API. Whoever may
talk to Oscar (`copilot:use`) asks for a code, sees what they have linked and ends it
(`/channels/mine`) -- their own alone; an operator sees and ends everybody's
(`/channels/bindings`).

`/channels/{channel}/webhook/{tenant_id}` is the exception and the only one in
oc8: it is called by Telegram or Meta, not by a user, so it cannot carry an oc8
token. Everything about it is built on that:

* the platform's own signature is checked FIRST, by the plugin, and a call that
  fails is refused before it is parsed -- an unauthenticated webhook that
  reaches the decision path is an open door to approving anything;
* the tenant is in the path because a tenant runs its OWN bot, so nothing here
  has to read across tenants to work out whose approval this is;
* it answers 200 to almost everything. Telegram retries a non-200 and Meta
  disables a webhook that keeps failing, so an error here costs the channel
  itself. What did not happen is said in the chat, not in the status code.

A `GET` on the same path is the platform's subscription check (Meta's
verification handshake), answered only by a channel with a `handshake`.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import select

from oc8 import models as m
from oc8.api.deps import (
    CurrentPrincipal,
    DbSession,
    client_address,
    require_departmental,
    require_permission,
    unguarded,
)
from oc8.authz.permissions import CHANNEL, COPILOT_USE, MANAGE, VIEW, perm
from oc8.authz.scope import scope_for_principal, subject_uuid_for
from oc8.authz.sign_in import SignInEnded
from oc8.channels.binding import (
    BindingError,
    channel_for,
    end_own,
    is_live,
    issue_code,
    own_links,
    revoke,
)
from oc8.channels.dispatch import (
    carries_content,
    has_to_be_linked_again,
    process_inbound,
    reaches,
)
from oc8.channels.registry import channels_for_tenant, label_of
from oc8.db.session import tenant_session
from oc8.events import webhooks
from oc8.schemas.base import CamelModel

logger = logging.getLogger(__name__)

router = APIRouter()

#: Looking and ending need no right: who loses the one to talk to Oscar must not be left with
#: a link they cannot see or end.
_OWN_LINKS_REASON = "every member sees and ends their own messenger links, and nobody else's"


class AvailableChannelDTO(CamelModel):
    id: str
    #: What its capa calls it.
    label: str
    #: Whether what oc8 says arrives there, or only a hint that something waits.
    carries_content: bool


class LinkCodeDTO(CamelModel):
    channel: str
    code: str
    expires_at: str


class OwnLinkDTO(CamelModel):
    id: str
    channel: str
    label: str
    #: As `BindingDTO.needs_relink`.
    needs_relink: bool
    #: Whether the caller's notices and approvals go here (`channels.binding.channel_for`).
    receives: bool
    created_at: str


class BindingDTO(CamelModel):
    id: str
    channel: str
    label: str
    user_id: str
    #: Deliberately NOT the account id. Which chat an approver reads is theirs;
    #: an operator needs to know a binding exists and be able to revoke it.
    bound: bool
    #: It is not known to be a direct chat, so nothing is sent there any more.
    needs_relink: bool = False
    created_at: str


class WebhookAck(BaseModel):
    ok: bool = True


async def _caller(db: DbSession, principal: CurrentPrincipal) -> m.OrgMember:
    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if member is None:  # pragma: no cover - `upsert=True` mints or raises
        # Raised, not asserted: `python -O` strips asserts.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "could not resolve the caller")
    return member


@router.get(
    "/channels",
    response_model=list[AvailableChannelDTO],
    dependencies=[Depends(require_departmental(perm(CHANNEL, VIEW), or_tenant_wide=COPILOT_USE))],
)
async def list_available_channels(
    db: DbSession, principal: CurrentPrincipal
) -> list[AvailableChannelDTO]:
    """Which channel ids this tenant can actually link to right now.

    Reuses `channels_for_tenant` (the same discovery `create_link_code` and the
    inbound webhook already trust) rather than hardcoding "telegram"/"whatsapp"
    here -- a plugin-contributed channel this tenant installed and enabled shows
    up with zero changes to this endpoint, matching how the credential-type
    registry stays capa-agnostic.
    """
    channels = await channels_for_tenant(db, tenant_id=principal.tenant_id)
    return [
        AvailableChannelDTO(id=channel, label=label_of(channel), carries_content=carries_content(i))
        for channel, i in sorted(channels.items(), key=lambda item: item[0])
    ]


@router.post(
    "/channels/{channel}/link",
    response_model=LinkCodeDTO,
    dependencies=[Depends(require_permission(COPILOT_USE))],
)
async def create_link_code(channel: str, db: DbSession, principal: CurrentPrincipal) -> LinkCodeDTO:
    """A code for the caller to send to the bot. Theirs alone -- it binds THEIR
    account, so it is minted for the authenticated subject and shown once.

    It says who the phone speaks for and gives no right: what that person may do from it
    is asked each time (`authz.off_request`).
    """
    channels = await channels_for_tenant(db, tenant_id=principal.tenant_id)
    if channel not in channels:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such approval channel")
    member = await _caller(db, principal)
    try:
        row = await issue_code(
            db,
            tenant_id=principal.tenant_id,
            user_id=_subject_id(principal),
            channel=channel,
            # Who this phone speaks for. Without it the binding is one nobody stands
            # behind, and `dispatch.decision_from` refuses it.
            member_id=member.id,
        )
    except BindingError as exc:
        # Removed while this request ran.
        raise SignInEnded from exc
    await db.commit()
    assert row.code is not None and row.code_expires_at is not None
    return LinkCodeDTO(channel=channel, code=row.code, expires_at=row.code_expires_at.isoformat())


@router.get(
    "/channels/mine",
    response_model=list[OwnLinkDTO],
    dependencies=[Depends(unguarded(_OWN_LINKS_REASON))],
)
async def list_own_links(db: DbSession, principal: CurrentPrincipal) -> list[OwnLinkDTO]:
    """What the caller has linked, and nothing of anybody else's."""
    member = await _caller(db, principal)
    own = {"tenant_id": principal.tenant_id, "member_id": member.id}
    rows = await own_links(db, **own)
    if not rows:
        return []
    channels = await channels_for_tenant(db, tenant_id=principal.tenant_id)
    receiving = await channel_for(db, **own, reaches=reaches(channels))
    return [
        OwnLinkDTO(
            id=str(r.id),
            channel=r.channel,
            label=label_of(r.channel),
            needs_relink=has_to_be_linked_again(channels.get(r.channel), r.external_id or ""),
            receives=receiving is not None and receiving.id == r.id,
            created_at=r.created_at.isoformat(),
        )
        for r in rows
    ]


@router.delete(
    "/channels/mine/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(unguarded(_OWN_LINKS_REASON))],
)
async def end_own_link(binding_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> None:
    """End a link of the caller's own. Every other id is answered alike."""
    member = await _caller(db, principal)
    if not await end_own(db, member=member, binding_id=binding_id, principal=principal):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such link")
    await db.commit()


@router.get(
    "/channels/bindings",
    response_model=list[BindingDTO],
    dependencies=[Depends(require_permission(perm(CHANNEL, VIEW)))],
)
async def list_bindings(db: DbSession, principal: CurrentPrincipal) -> list[BindingDTO]:
    """Every live binding in the tenant. An operator has to be able to see who
    can approve from a phone -- that is the question an audit asks first."""
    rows = (await db.execute(select(m.ApprovalChannelBinding).where(is_live()))).scalars().all()
    channels = await channels_for_tenant(db, tenant_id=principal.tenant_id) if rows else {}
    return [
        BindingDTO(
            id=str(r.id),
            channel=r.channel,
            label=label_of(r.channel),
            user_id=str(r.user_id),
            bound=True,
            needs_relink=has_to_be_linked_again(channels.get(r.channel), r.external_id or ""),
            created_at=r.created_at.isoformat(),
        )
        for r in rows
    ]


@router.delete(
    "/channels/bindings/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission(perm(CHANNEL, MANAGE)))],
)
async def revoke_binding(binding_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> None:
    member = await _caller(db, principal)
    row = await revoke(
        db,
        tenant_id=principal.tenant_id,
        binding_id=binding_id,
        by=member,
        principal=principal,
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such binding")
    await db.commit()


@router.post(
    "/channels/{channel}/webhook/{tenant_id}",
    response_model=WebhookAck,
    dependencies=[
        Depends(
            unguarded("authenticated by the messenger's webhook signature, not by an operator role")
        )
    ],
)
async def webhook(channel: str, tenant_id: uuid.UUID, request: Request) -> WebhookAck:
    """A platform calling in. See the module docstring for why this is different.

    Its own session rather than the request-scoped one: there is no principal to
    derive a tenant from, so the tenant comes from the path and the session is
    bound to it explicitly.
    """
    body = await request.body()
    async with tenant_session(tenant_id) as db:
        channels = await channels_for_tenant(db, tenant_id=tenant_id)
        impl = channels.get(channel)
        if impl is None:
            # 404 rather than a hint: an unconfigured channel and a wrong tenant
            # id should look identical from outside.
            raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")

        if not await impl.verify_inbound(headers=dict(request.headers), body=body):
            logger.warning("rejected an unsigned %s webhook for %s", channel, tenant_id)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not found")

        try:
            update: Any = await request.json()
        except Exception:
            return WebhookAck()
        if not isinstance(update, dict):
            return WebhookAck()

        await process_inbound(db, impl, tenant_id=tenant_id, channel=channel, update=update)
        return WebhookAck()


@router.get(
    "/channels/{channel}/webhook/{tenant_id}",
    response_class=PlainTextResponse,
    dependencies=[
        Depends(
            unguarded(
                "a messenger's subscription check, answered only when the channel's own "
                "handshake accepts it, not by an operator role"
            )
        )
    ],
)
async def webhook_handshake(
    channel: str, tenant_id: uuid.UUID, request: Request
) -> PlainTextResponse:
    """Meta's verification handshake for an approval channel: `200
    text/plain` with the challenge the channel's optional `handshake(query)`
    returns, else the same 404 for every refusal -- an unknown organisation
    or channel, a channel without a handshake, a wrong token, a challenge not
    fit to echo (`webhooks.echoable_challenge`).

    Held to the per-address limit of the pushed-event webhooks before
    anything is read (`webhooks.within_sender_rate` -- the same bucket as
    `/events/{capa}/webhook/{tenant_id}`, so a platform's egress counts once
    across both). A refused check counts towards the organisation's lockout
    (`webhooks.record_failure`), and while it is locked every check is
    refused with 429, as the events handshake refuses one it cannot route:
    guessing the verify token is held to the same budget as forging a
    signature."""
    if not await webhooks.within_sender_rate(tenant_id, client_address(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many requests")
    if await webhooks.organisation_locked(tenant_id):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many requests")
    async with tenant_session(tenant_id) as db:
        channels = await channels_for_tenant(db, tenant_id=tenant_id)
    handshake = getattr(channels.get(channel), "handshake", None)
    if not callable(handshake):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    challenge = await webhooks.ask_handshake(handshake, dict(request.query_params))
    if challenge is None:
        logger.warning("refused a %s webhook handshake for %s", channel, tenant_id)
        await webhooks.record_failure(tenant_id)
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return PlainTextResponse(challenge)


def _subject_id(principal: Any) -> uuid.UUID:
    """The authenticated user as a uuid.

    Derived from the subject when it is not already one (dev logins use a name),
    so a binding is always attributable to something stable rather than to
    whatever string an identity provider happened to send.

    The derivation itself lives in `authz.scope.subject_uuid_for`, which is what
    `org_member.subject_uuid` is written from. It was duplicated here, and the
    day the two copies disagreed every binding in the system would have pointed
    at a person who does not exist.
    """
    return subject_uuid_for(str(getattr(principal, "subject", "") or ""))
