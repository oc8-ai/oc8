"""What a member watches on the map. Only one's own, and what is hidden and what is not
there get one and the same answer."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, holds, require_permission, unguarded
from oc8.api.v1.world import Cursor, Kind, Paged, nothing
from oc8.api.v1.world import _question as question
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.data_rights.asker import subject_asker
from oc8.modelrouter.subscription_guard import SubscriptionModelNotManualOnly
from oc8.schemas.dto import (
    WorldHistoryDTO,
    WorldWatchChoicesDTO,
    WorldWatchCreateDTO,
    WorldWatchDTO,
)
from oc8.schemas.requests import ChangeWorldWatchRequest
from oc8.world.sight import WorldSight
from oc8.world.watch import store
from oc8.world.watch.knows import is_login_refused
from oc8.world.watch.wanted import (
    Place,
    Wanted,
    is_offered,
    is_without_own_login,
    place_of,
    watch_on,
)
from oc8.world.watch.whom import why_not

router = APIRouter(prefix="/world/watches")
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
#: Whoever may no longer look at the map still sees that they have watches, and ends them.
_OWN = [Depends(unguarded("one's own watches; what they are on needs `world:view`, asked inside"))]


@router.get("/choices", response_model=WorldWatchChoicesDTO, dependencies=_VIEW)
async def list_choices(
    db: DbSession,
    principal: CurrentPrincipal,
    ref_id: Annotated[uuid.UUID | None, Query(alias="refId")] = None,
    list_kind: Annotated[Kind | None, Query(alias="listKind")] = None,
) -> WorldWatchChoicesDTO:
    """What can be watched at the thing of `refId` or on the list of `listKind`."""
    if (ref_id is None) == (list_kind is None):
        raise _refused("one_thing_or_one_list")
    async with _question(db, principal) as sight:
        place = await _place(db, sight, ref_id, list_kind)
    return WorldWatchChoicesDTO.model_validate(place.choices)


@router.get("", response_model=list[WorldWatchDTO], dependencies=_OWN)
async def list_watches(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> list[WorldWatchDTO]:
    member_id = await _member(db, principal)
    if member_id is None:
        return []
    whose = {"tenant_id": principal.tenant_id, "member_id": member_id}
    if await holds(request, db, principal, perm(WORLD, VIEW)):
        async with _question(db, principal) as sight:
            found = await store.listed(db, sight, **whose)
    else:
        found = await store.listed(db, None, **whose)
    return [WorldWatchDTO.model_validate(one) for one in found]


@router.post(
    "", response_model=WorldWatchDTO, status_code=status.HTTP_201_CREATED, dependencies=_VIEW
)
async def add_watch(
    body: WorldWatchCreateDTO, db: DbSession, principal: CurrentPrincipal
) -> WorldWatchDTO:
    """At a thing or on a list the person sees, of what `choices` offers there."""
    member_id = await _member(db, principal)
    if member_id is None:
        raise nothing()
    agent = None
    if body.agent_id is not None:
        agent = await db.get(m.Agent, body.agent_id)
        # One answer for whatever is missing, as asked again at every start.
        if agent is None or await why_not(db, member_id, agent) is not None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "agent_not_found"})
    async with _question(db, principal) as sight:
        wanted = _wanted(body)
        place = await _place(db, sight, body.ref_id, body.list_kind)
        spot = place.spot
        if not is_offered(wanted, place.choices, sight.can_be_open):
            raise _refused("not_offered")
        # An agent is never started by what only their own login shows.
        if agent is not None and not await is_without_own_login(db, sight, wanted, spot):
            raise _refused("only_by_own_login")
        on, card = watch_on(wanted, spot), spot.card if spot is not None else None
        tenant_id = principal.tenant_id
        try:
            if agent is not None:
                task = (body.task or "").strip()
                made = await store.add_starting(
                    db,
                    on,
                    card,
                    tenant_id=tenant_id,
                    member_id=member_id,
                    name=body.name,
                    agent=agent,
                    task=task,
                )
            else:
                made = await store.add(
                    db,
                    on,
                    card,
                    tenant_id=tenant_id,
                    member_id=member_id,
                    name=body.name,
                    own_login=body.own_login,
                )
        except SubscriptionModelNotManualOnly:
            raise _refused("agent_not_by_itself") from None
        except store.TooMany:
            raise HTTPException(status.HTTP_409_CONFLICT, {"code": "too_many_watches"}) from None
        made = replace(made, own_login_refused=made.own_login and is_login_refused(sight, on))
    return WorldWatchDTO.model_validate(made)


@router.patch("/{watch_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_OWN)
async def change_watch(
    watch_id: uuid.UUID, _: ChangeWorldWatchRequest, db: DbSession, principal: CurrentPrincipal
) -> None:
    """Takes back that the own login may be asked while the person is away. No system is
    asked for this, so none can hold it up."""
    member_id = await _member(db, principal)
    if member_id is None or not await store.no_own_login(
        db, watch_id, tenant_id=principal.tenant_id, member_id=member_id
    ):
        raise nothing()


@router.delete("/{watch_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_OWN)
async def end_watch(watch_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> None:
    member_id = await _member(db, principal)
    if member_id is None or not await store.end(
        db, watch_id, tenant_id=principal.tenant_id, member_id=member_id
    ):
        raise nothing()


@router.get("/{watch_id}/news", response_model=WorldHistoryDTO, dependencies=_VIEW)
async def list_news(
    watch_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal, cursor: Cursor = None
) -> WorldHistoryDTO:
    """What the person was told of, as far as they may see it now."""
    paged = Paged(principal, "watch", watch_id)
    after = paged.after(cursor)
    member_id = await _member(db, principal)
    if member_id is None:
        raise nothing()
    async with _question(db, principal, heavy=True) as sight:
        found = await store.news(db, sight, watch_id, member_id=member_id, after=after)
    if found is None:
        raise nothing()
    answer = WorldHistoryDTO.model_validate(found)
    return answer.model_copy(update={"cursor": paged.cursor(found.next)})


@asynccontextmanager
async def _question(
    db: AsyncSession, principal: CurrentPrincipal, *, heavy: bool = False
) -> AsyncIterator[WorldSight]:
    async with question(db, principal, heavy=heavy) as sight:
        sight.asking.spares_refused = True
        yield sight


async def _member(db: AsyncSession, principal: CurrentPrincipal) -> uuid.UUID | None:
    """Who is signed in; None for a token of nobody who is a member."""
    if principal.kind != "operator":
        return None
    return (await subject_asker(db, principal.tenant_id, principal.subject)).member_id


async def _place(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID | None, list_kind: str | None
) -> Place:
    place = await place_of(db, sight, ref_id, list_kind)
    if place is None:
        raise nothing(sight.silent)
    return place


def _wanted(body: WorldWatchCreateDTO) -> Wanted:
    return Wanted(
        body.ref_id,
        body.list_kind,
        tuple((one.kind, one.what) for one in body.events),
        open_only=body.open_only,
        link=(body.link.kind, body.link.open) if body.link is not None else None,
    )


def _refused(code: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": code})
