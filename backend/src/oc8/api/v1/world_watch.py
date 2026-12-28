"""What a member watches on the map. Only one's own, and what is hidden and what is not
there get one and the same answer."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, holds, require_permission, unguarded
from oc8.api.v1.world import Cursor, Kind, Paged, nothing
from oc8.api.v1.world import _question as question
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.copilot.agent_match import member_may_run_agent
from oc8.data_rights.asker import Asker, subject_asker
from oc8.modelrouter.subscription_guard import SubscriptionModelNotManualOnly
from oc8.schemas.dto import (
    WorldHistoryDTO,
    WorldWatchChoicesDTO,
    WorldWatchCreateDTO,
    WorldWatchDTO,
)
from oc8.schemas.requests import ChangeWorldWatchRequest
from oc8.world import read
from oc8.world.sight import WorldSight, world_sight
from oc8.world.watch import choices, store
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import is_login_refused

router = APIRouter(prefix="/world/watches")
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
#: Whoever may no longer look at the map still sees that they have watches, and ends them.
_OWN = [Depends(unguarded("one's own watches; what they are on needs `world:view`, asked inside"))]
_RECORD: Final = ("system_key", "target", "entity", "record_id")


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
        found, _ = await _offered(db, sight, ref_id, list_kind)
    return WorldWatchChoicesDTO.model_validate(found)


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
        # By the role they have here: there is no token when it starts the agent.
        if agent is None or not await member_may_run_agent(db, member_id=member_id, agent=agent):
            raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "agent_not_found"})
    async with _question(db, principal) as sight:
        offered, spot = await _offered(db, sight, body.ref_id, body.list_kind)
        if not _is_offered(body, offered, sight.can_be_open):
            raise _refused("not_offered")
        if agent is not None and not await _is_without_own_login(db, sight, body, spot):
            raise _refused("only_by_own_login")
        on, card = _watch_on(body, spot), spot.card if spot is not None else None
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


async def _offered(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID | None, list_kind: str | None
) -> tuple[choices.Choices, read.Spot | None]:
    """Of a thing with its record."""
    if list_kind is not None:
        return await choices.on_list(db, sight, list_kind), None
    assert ref_id is not None
    spot = await read.spot(db, sight, ref_id)
    if spot is None:
        raise nothing(sight.silent)
    return await choices.at_thing(db, sight, spot.ref), spot


async def _is_without_own_login(
    db: AsyncSession, sight: WorldSight, body: WorldWatchCreateDTO, spot: read.Spot | None
) -> bool:
    """Whether they see it as well while they are away: an agent is never started by what
    only their own login shows."""
    if spot is not None:
        return bool(await read.seen_without_asking(db, sight, {spot.ref.id}))
    away = await world_sight(
        db, asker=Asker("person", sight.member_id), agent=None, own_login=False
    )
    return body.list_kind in away.shows


def _is_offered(
    body: WorldWatchCreateDTO, offered: choices.Choices, open_kinds: frozenset[str]
) -> bool:
    events = {(one.kind, what) for one in offered.events for what in one.what}
    if not {(one.kind, one.what) for one in body.events} <= events:
        return False
    if body.open_only and body.list_kind not in open_kinds:
        return False
    if body.link is None:
        return True
    can_be_open = {one.kind: one.has_open for one in offered.links}.get(body.link.kind)
    return can_be_open is not None and (can_be_open or not body.link.open)


def _watch_on(body: WorldWatchCreateDTO, spot: read.Spot | None) -> WatchOn:
    link = body.link
    return WatchOn.parse(
        {
            "kind": "thing" if spot is not None else "list",
            **(dict(zip(_RECORD, spot.name, strict=True)) if spot is not None else {}),
            "list_kind": body.list_kind,
            "open_only": body.open_only,
            "events": [f"{one.kind}:{one.what}" for one in body.events],
            "link_kind": link.kind if link is not None else None,
            "link_open": link.open if link is not None else None,
            "since": dt.datetime.now(dt.UTC),
        }
    )


def _refused(code: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": code})
