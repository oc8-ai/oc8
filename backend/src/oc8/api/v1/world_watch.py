"""What a member watches on the map. Only one's own, and what is hidden and what is not
there get one and the same answer."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.api.v1.world import Kind, nothing
from oc8.api.v1.world import _question as question
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.schemas.dto import WorldWatchChoicesDTO
from oc8.world import read
from oc8.world.watch import choices

router = APIRouter(prefix="/world/watches")
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]


@router.get("/choices", response_model=WorldWatchChoicesDTO, dependencies=_VIEW)
async def list_choices(
    db: DbSession,
    principal: CurrentPrincipal,
    ref_id: Annotated[uuid.UUID | None, Query(alias="refId")] = None,
    list_kind: Annotated[Kind | None, Query(alias="listKind")] = None,
) -> WorldWatchChoicesDTO:
    """What can be watched at the thing of `refId` or on the list of `listKind`."""
    if (ref_id is None) == (list_kind is None):
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
        raise HTTPException(code, {"code": "one_thing_or_one_list"})
    async with question(db, principal) as sight:
        if list_kind is not None:
            found = await choices.on_list(db, sight, list_kind)
        else:
            assert ref_id is not None
            spot = await read.spot(db, sight, ref_id)
            if spot is None:
                raise nothing(sight.silent)
            found = await choices.at_thing(db, sight, spot.ref)
    return WorldWatchChoicesDTO.model_validate(found)
