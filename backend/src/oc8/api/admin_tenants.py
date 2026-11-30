"""Service-to-service routes for one organisation, called by the deployment
that embeds oc8 -- not by a member, and not under `/api/v1`.

They authenticate with the deployment's static service bearer
(`Settings.tenant_provisioning_token`), the same credential an edition's own
`/admin/tenants` routes expect, and carry no principal. With no token
configured every request is refused.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, status

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.modelrouter.auto_defaults import refresh_default_auto
from oc8.schemas.base import CamelModel

router = APIRouter()


def require_service_token(authorization: Annotated[str | None, Header()] = None) -> None:
    """401 unless the request carries `Authorization: Bearer <service token>`.
    An empty configured token matches nothing, not the empty bearer."""
    token = get_settings().tenant_provisioning_token
    if (
        not token
        or authorization is None
        or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode())
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unauthorized")


class DefaultAutoResult(CamelModel):
    result: Literal["created", "updated", "unchanged", "skipped"]


@router.post(
    "/admin/tenants/{tenant_id}/default-auto",
    response_model=DefaultAutoResult,
    dependencies=[Depends(require_service_token)],
)
async def refresh_tenant_default_auto(tenant_id: uuid.UUID) -> DefaultAutoResult:
    """Re-apply the deployment's default Auto tiers to one organisation
    (`oc8.modelrouter.auto_defaults.refresh_default_auto`) and commit.

    Runs in a session bound to the organisation, so row-level security
    applies to everything it reads and writes. `skipped` is a 200 too: an
    Auto model an admin owns is left alone on purpose.
    """
    async with tenant_session(tenant_id) as db:
        if await db.get(m.Organization, tenant_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
        return DefaultAutoResult(result=await refresh_default_auto(db, tenant_id))
