"""A member's own appointments, mails and chats (`oc8.world.own`), for that member alone.

Whose they are is said by the session and nothing else: no route takes a member, and a
source or a cursor of somebody else is answered as one that does not exist. No right is
asked for, as nobody could give or take this one; without `world:view` an entry names no
record of the map.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AfterValidator, AwareDatetime

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, holds, unguarded
from oc8.api.v1.connections import integration_names
from oc8.api.v1.world import Cursor, Paged, Text, nothing, sight_of, too_many
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.data_rights.asker import subject_asker
from oc8.schemas.dto import (
    OwnEntriesDTO,
    OwnEntryDTO,
    OwnLookDTO,
    OwnSourceDTO,
    OwnSwitchedOnDTO,
    OwnTrouble,
)
from oc8.world.asking import SOON_S, own_place
from oc8.world.own import read, sources

router = APIRouter(prefix="/world/own")
_OWN = [Depends(unguarded("the signed-in member's own, whom the session alone names"))]

#: The codes of `own.contract.OwnProblem` by what the member can do. Another is `failed`.
_TROUBLE: Final[Mapping[str, OwnTrouble]] = {
    "login_refused": "login_refused",
    "login_incomplete": "login_refused",
    "scope_missing": "scope_missing",
    "no_mailbox": "no_mailbox",
    "no_service": "no_service",
    "unreachable": "not_reachable",
    "no_answer": "not_reachable",
    "busy": "not_reachable",
}


def _is_a_time(at: dt.datetime | None) -> dt.datetime | None:
    """As it was said: an all-day appointment goes by the day there."""
    if at is not None:
        try:
            at.astimezone(dt.UTC)
        except OverflowError:
            raise ValueError("no such time in UTC") from None
    return at


Time = Annotated[AwareDatetime | None, AfterValidator(_is_a_time)]


async def _member(db: DbSession, principal: CurrentPrincipal) -> uuid.UUID | None:
    """Who is signed in; None for a token of nobody who is a member."""
    if principal.kind != "operator":
        return None
    return (await subject_asker(db, principal.tenant_id, principal.subject)).member_id


@router.get("/sources", response_model=list[OwnSourceDTO], dependencies=_OWN)
async def list_own_sources(db: DbSession, principal: CurrentPrincipal) -> list[OwnSourceDTO]:
    member_id = await _member(db, principal)
    if member_id is None:
        return []
    return await _told(
        db, await sources.listed(db, tenant_id=principal.tenant_id, member_id=member_id)
    )


@router.post("/sources/{source_id}/on", response_model=OwnSwitchedOnDTO, dependencies=_OWN)
async def switch_own_on(
    source_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> OwnSwitchedOnDTO:
    """One that is paused goes on where it was; one that is read is left alone. Where the
    login lacks a scope for it, the answer says so and nothing changes. What is read only
    when its member looks waits as after a look, also if it was off in between."""
    return await _switch(db, principal, source_id, on=True)


@router.post("/sources/{source_id}/off", response_model=OwnSourceDTO, dependencies=_OWN)
async def switch_own_off(
    source_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> OwnSourceDTO:
    """What was stored of it is deleted."""
    return await _switch(db, principal, source_id, on=False)


@router.post("/look", response_model=OwnLookDTO, dependencies=_OWN)
async def look_at_own(db: DbSession, principal: CurrentPrincipal) -> OwnLookDTO:
    """The person opened the page or wants it read again. What is read only then is due,
    unless it just was. For a person alone: a timer or an agent that called this would ask
    a system more often than it allows."""
    member_id = await _member(db, principal)
    if member_id is None:
        raise nothing()
    reading = await sources.look(
        db, tenant_id=principal.tenant_id, member_id=member_id, now=dt.datetime.now(dt.UTC)
    )
    return OwnLookDTO(reading=reading)


async def _switch(
    db: DbSession, principal: CurrentPrincipal, source_id: uuid.UUID, *, on: bool
) -> OwnSwitchedOnDTO:
    member_id = await _member(db, principal)
    if member_id is None:
        raise nothing()
    done = await sources.switch(
        db,
        source_id,
        tenant_id=principal.tenant_id,
        member_id=member_id,
        on=on,
        now=dt.datetime.now(dt.UTC),
    )
    if done is None:
        raise nothing()
    [told] = await _told(db, [done])
    return OwnSwitchedOnDTO(**told.model_dump(), reading=done.is_due)


async def _told(db: DbSession, found: list[sources.OwnSource]) -> list[OwnSourceDTO]:
    if not found:
        return []
    by_provider, by_type = await integration_names(db)
    told = []
    for one in found:
        login = one.login
        if isinstance(login, m.Credential):
            integration = by_type.get(login.credential_type)
        else:
            integration = by_provider.get(login.provider) if login is not None else None
        answer = {
            "id": one.id,
            "feed": one.feed,
            "account": one.account,
            "state": one.state,
            "problem": _TROUBLE.get(one.problem, "failed") if one.problem else None,
            "connection_id": login.id if login is not None else None,
            "integration": integration,
            "read_at": one.read_at,
        }
        told.append(OwnSourceDTO.model_validate(answer))
    return told


def _too_broad() -> HTTPException:
    """Asks for less, whatever there was."""
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "too_broad"})


@router.get("/entries", response_model=OwnEntriesDTO, dependencies=_OWN)
async def list_own_entries(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    ref: uuid.UUID | None = None,
    q: Annotated[Text, Query(max_length=200)] = "",
    kind: Literal["appointment", "mail", "chat"] | None = None,
    since: Time = None,
    until: Time = None,
    order: Literal["asc", "desc"] = "desc",
    cursor: Cursor = None,
    limit: Annotated[int, Query(ge=1, le=read.MOST_ENTRIES)] = read.MOST_ENTRIES,
) -> OwnEntriesDTO:
    """By when they begin. Of a `ref` that is hidden there is nothing, as of one that is
    not there."""
    paged = Paged(principal, "own", ref, q, kind, since, until, order)
    after = paged.after(cursor)
    member_id = await _member(db, principal)
    if member_id is None:
        return OwnEntriesDTO(entries=[])
    async with own_place(member_id) as taken:
        if not taken:
            raise too_many(SOON_S)
        try:
            found = await read.entries(
                db,
                await sight_of(db, principal),
                member_id=member_id,
                text=q,
                ref_id=ref,
                kinds=[kind] if kind is not None else (),
                since=since,
                until=until,
                order=order,
                after=after,
                limit=limit,
                with_map=await holds(request, db, principal, perm(WORLD, VIEW)),
            )
        except read.TooBroad:
            raise _too_broad() from None
    return OwnEntriesDTO(
        entries=[OwnEntryDTO.model_validate(one) for one in found.entries],
        cursor=paged.cursor(found.next),
    )
