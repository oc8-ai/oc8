"""Inbound webhook ingress. Authenticated by per-source signature, not bearer.

`/events/{source}` is the built-in GitHub ingress. `/events/{capa}/webhook/
{tenant_id}` is where an outside system pushes the events of a capa's webhook
source (`oc8.events.webhooks`): like `/channels/{channel}/webhook/{tenant_id}`
it is called by that system, not by a user, so it carries no oc8 token and
the capa's own signature check is its whole authentication. The tenant is in
the path so nothing here reads across organisations.
"""

from __future__ import annotations

import json
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from oc8.api.deps import client_address, unguarded
from oc8.config import get_settings
from oc8.events import webhooks
from oc8.events.dispatcher import get_dispatcher
from oc8.events.github import parse_github_event, verify_github_signature

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post(
    "/events/{source}",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(
            unguarded("authenticated by the sender's webhook signature, not by an operator role")
        )
    ],
)
async def ingest(source: str, request: Request) -> dict[str, int]:
    body = await request.body()
    if source != "github":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown event source")
    settings = get_settings()
    sig = request.headers.get("X-Hub-Signature-256")
    if not verify_github_signature(settings.github_webhook_secret, body, sig):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad signature")

    payload = json.loads(body) if body else {}
    event = parse_github_event(request.headers, payload)
    dispatched = await get_dispatcher().dispatch(event)
    return {"dispatched": dispatched}


class PushedAck(BaseModel):
    ok: bool = True


def _too_many() -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many requests")


def _too_large() -> HTTPException:
    return HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")


async def _capped_body(request: Request) -> bytes:
    """The body, refused (413) once it passes `webhooks.MAX_BODY_BYTES`: the
    declared length before a byte is read, the bytes while reading."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > webhooks.MAX_BODY_BYTES:
        raise _too_large()
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > webhooks.MAX_BODY_BYTES:
            raise _too_large()
    return bytes(body)


@router.post(
    "/events/{capa}/webhook/{tenant_id}",
    response_model=PushedAck,
    dependencies=[
        Depends(
            unguarded(
                "authenticated by the capa's check of the sender's signature against one of "
                "the organisation's logins, not by an operator role"
            )
        )
    ],
)
async def ingest_pushed(capa: str, tenant_id: uuid.UUID, request: Request) -> PushedAck:
    """An outside system pushing a capa's events (`oc8.events.webhooks`).

    The sender's own allowance first, before the body is read; then the
    body cap; then verification; then the events are taken in -- runs
    queued and committed -- before the answer, so a 200 means nothing is
    lost, and a 500 means the sender should retry.

    An unknown organisation and a capa it has not enabled answer the same
    404; a call no login verifies a bare 401 -- neither says which part was
    wrong."""
    sender = client_address(request)
    if not await webhooks.within_sender_rate(tenant_id, sender):
        raise _too_many()
    body = await _capped_body(request)
    if await webhooks.refused_by_lockout(capa, tenant_id, request.headers, body):
        raise _too_many()
    try:
        delivery = await webhooks.accept(capa, tenant_id, request.headers, body)
    except webhooks.WebhookNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found") from None
    except webhooks.WebhookUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "try again later") from None
    except webhooks.WebhookUnverified:
        logger.warning("rejected an unverified %s webhook for %s", capa, tenant_id)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unauthorized") from None
    except webhooks.WebhookAmbiguous:
        raise HTTPException(status.HTTP_409_CONFLICT, "ambiguous") from None
    # Verified: the per-address limit is for calls nobody vouched for, so
    # this one gives its slot back; the login's own limit counts it instead.
    await webhooks.release_sender_rate(tenant_id, sender)
    if not await webhooks.within_login_rate(delivery):
        raise _too_many()
    try:
        await webhooks.deliver(delivery)
    except webhooks.WebhookIntakeFailed:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "not taken in, try again"
        ) from None
    return PushedAck()
