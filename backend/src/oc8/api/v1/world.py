"""The map of the records in connected systems. Switching a system on and off is
an administrator's, tenant-wide: it reads with a login of the organisation. What is
on it everybody sees by their own data rights (`world.read`), an administrator too.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.authz.permissions import MANAGE, VIEW, WORLD, WORLD_CORRECT, perm
from oc8.data_rights.asker import subject_asker
from oc8.schemas.dto import (
    NamedDTO,
    WorldAreaPreviewDTO,
    WorldChangesDTO,
    WorldFoundDTO,
    WorldKindPreviewDTO,
    WorldPreviewDTO,
    WorldSourceDTO,
    WorldStepDTO,
    WorldSuggestionDTO,
    WorldThingDTO,
)
from oc8.schemas.requests import (
    ChangeWorldSourceRequest,
    CorrectWorldRequest,
    SwitchOnWorldSourceRequest,
)
from oc8.world import read
from oc8.world.joins import MapBusy, correct, withdraw
from oc8.world.preview import preview
from oc8.world.problems import WorldProblem
from oc8.world.sight import WorldSight, world_sight
from oc8.world.sources import (
    change_login,
    confirm_gone,
    connection_of,
    go_on,
    login_of,
    never_read,
    organisation_login,
    pause,
    source_connection,
    source_of,
    switch_off,
    switch_on,
)

router = APIRouter(prefix="/world")
_MANAGE = [Depends(require_permission(perm(WORLD, MANAGE)))]
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
_CORRECT = [Depends(require_permission(WORLD_CORRECT))]
Kinds = Annotated[list[str], Query(max_length=20)]

_STATUS = {
    "unknown_connection": status.HTTP_404_NOT_FOUND,
    "unknown_login": status.HTTP_404_NOT_FOUND,
    "unknown_source": status.HTTP_404_NOT_FOUND,
    "no_map": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "personal_login": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "wrong_login": status.HTTP_422_UNPROCESSABLE_ENTITY,
}


@contextmanager
def _problems() -> Iterator[None]:
    try:
        yield
    except WorldProblem as exc:
        code = _STATUS.get(exc.code, status.HTTP_409_CONFLICT)
        raise HTTPException(code, {"code": exc.code}) from None


@router.get("/sources", response_model=list[WorldSourceDTO], dependencies=_MANAGE)
async def list_sources(db: DbSession, principal: CurrentPrincipal) -> list[WorldSourceDTO]:
    rows = await db.execute(
        select(m.WorldSource, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == m.WorldSource.connection_id)
        .where(m.WorldSource.tenant_id == principal.tenant_id)
        .order_by(m.McpConnection.name, m.WorldSource.id)
    )
    return [await _source(db, source, conn) for source, conn in rows.tuples().all()]


@router.post("/sources/preview", response_model=WorldPreviewDTO, dependencies=_MANAGE)
async def preview_source(
    body: SwitchOnWorldSourceRequest, db: DbSession, principal: CurrentPrincipal
) -> WorldPreviewDTO:
    with _problems():
        conn = await connection_of(db, principal.tenant_id, body.connection_id)
        login = await organisation_login(
            db,
            conn,
            credential_id=body.credential_id,
            oauth_connection_id=body.oauth_connection_id,
        )
        found = await preview(db, conn=conn, login=login)
    return WorldPreviewDTO(
        areas=[
            WorldAreaPreviewDTO(
                area=area.area,
                kinds=[
                    WorldKindPreviewDTO(
                        entity=kind.entity,
                        kind=kind.kind,
                        fields=kind.fields,
                        count=kind.count,
                        problem=kind.problem,
                    )
                    for kind in area.kinds
                ],
                departments=[NamedDTO(id=row.id, name=row.name) for row in area.departments],
            )
            for area in found.areas
        ],
        name_shared=found.name_shared,
        elsewhere=found.elsewhere,
    )


@router.post(
    "/sources",
    response_model=WorldSourceDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=_MANAGE,
)
async def switch_source_on(
    body: SwitchOnWorldSourceRequest, db: DbSession, principal: CurrentPrincipal
) -> WorldSourceDTO:
    with _problems():
        conn = await connection_of(db, principal.tenant_id, body.connection_id)
        login = await organisation_login(
            db,
            conn,
            credential_id=body.credential_id,
            oauth_connection_id=body.oauth_connection_id,
            hold=True,
        )
        source = await switch_on(db, principal=principal, conn=conn, login=login)
    return await _source(db, source, conn)


@router.patch("/sources/{source_id}", response_model=WorldSourceDTO, dependencies=_MANAGE)
async def change_source(
    source_id: uuid.UUID,
    body: ChangeWorldSourceRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> WorldSourceDTO:
    with _problems():
        conn = await source_connection(db, principal.tenant_id, source_id)
        login = None
        if body.paused is None and body.confirm_gone is None:
            login = await organisation_login(
                db,
                conn,
                credential_id=body.credential_id,
                oauth_connection_id=body.oauth_connection_id,
                hold=True,
            )
        # After the login, as an edit of one locks them.
        source = await source_of(db, principal.tenant_id, source_id)
        if login is not None:
            await change_login(db, source, principal=principal, login=login)
        elif body.confirm_gone:
            await confirm_gone(db, source, principal=principal)
        elif body.paused:
            await pause(db, source, principal=principal)
        else:
            await go_on(db, source, principal=principal)
    return await _source(db, source, conn)


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_MANAGE)
async def switch_source_off(
    source_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> None:
    with _problems():
        source = await source_of(db, principal.tenant_id, source_id)
        await switch_off(db, source, principal=principal)


async def _source(db: AsyncSession, source: m.WorldSource, conn: m.McpConnection) -> WorldSourceDTO:
    login = await login_of(db, source)
    rows = await db.scalars(select(m.WorldCursor).where(m.WorldCursor.source_id == source.id))
    # Without a kind this login never could read: there is nothing to wait for.
    cursors = [cursor for cursor in rows if not never_read(cursor)]
    totals = [cursor.total for cursor in cursors if cursor.total is not None]
    times = [cursor.last_ok_at for cursor in cursors if cursor.last_ok_at is not None]
    every = bool(cursors)
    return WorldSourceDTO.model_validate(
        {
            "id": source.id,
            "connection_id": conn.id,
            "name": conn.name,
            "credential_id": source.credential_id,
            "oauth_connection_id": source.oauth_connection_id,
            "login": _label(login),
            "state": source.state,
            "problem": source.problem,
            "done": sum(cursor.done for cursor in cursors),
            "total": sum(totals) if every and len(totals) == len(cursors) else None,
            "updated_at": min(times) if every and len(times) == len(cursors) else None,
        }
    )


def _label(login: m.Credential | m.OAuthConnection | None) -> str | None:
    if login is None:
        return None
    return login.name if isinstance(login, m.Credential) else login.account_label


# ----------------------------------------------------------------- what is on it


async def _sight(db: AsyncSession, principal: CurrentPrincipal) -> WorldSight:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    return await world_sight(db, asker=asker, agent=None, own_login=True)


def _nothing() -> HTTPException:
    """For what is hidden, what is not there and what does not hang together: which
    of them it is, is not said."""
    return HTTPException(status.HTTP_404_NOT_FOUND, {"code": "nothing_to_see"})


@router.get("/search", response_model=WorldFoundDTO, dependencies=_VIEW)
async def search_things(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    kinds: Kinds = [],  # noqa: B006
    limit: Annotated[int, Query(ge=1, le=read.MOST_FOUND)] = 20,
) -> WorldFoundDTO:
    sight = await _sight(db, principal)
    return WorldFoundDTO.model_validate(await read.search(db, sight, q, kinds=kinds, limit=limit))


@router.get("/things/{ref_id}", response_model=WorldThingDTO, dependencies=_VIEW)
async def view_thing(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> WorldThingDTO:
    thing = await read.view(db, await _sight(db, principal), ref_id)
    if thing is None:
        raise _nothing()
    return WorldThingDTO.model_validate(thing)


@router.get("/path", response_model=list[WorldStepDTO], dependencies=_VIEW)
async def find_path(
    db: DbSession,
    principal: CurrentPrincipal,
    a: uuid.UUID,
    b: uuid.UUID,
    steps: Annotated[int, Query(ge=1, le=read.MOST_STEPS)] = read.MOST_STEPS,
) -> list[WorldStepDTO]:
    found = await read.path(db, await _sight(db, principal), a, b, steps=steps)
    if found is None:
        raise _nothing()
    return [WorldStepDTO.model_validate(step) for step in found]


@router.get("/changes", response_model=WorldChangesDTO, dependencies=_VIEW)
async def list_changes(
    db: DbSession,
    principal: CurrentPrincipal,
    since: AwareDatetime,
    kinds: Kinds = [],  # noqa: B006
    limit: Annotated[int, Query(ge=1, le=read.MOST_CHANGES)] = 50,
) -> WorldChangesDTO:
    sight = await _sight(db, principal)
    found = await read.changes(db, sight, since, kinds=kinds, limit=limit)
    return WorldChangesDTO.model_validate(found)


@router.get("/suggestions", response_model=list[WorldSuggestionDTO], dependencies=_VIEW)
async def list_suggestions(db: DbSession, principal: CurrentPrincipal) -> list[WorldSuggestionDTO]:
    found = await read.suggestions(db, await _sight(db, principal))
    return [WorldSuggestionDTO.model_validate(one) for one in found]


@router.post("/corrections", status_code=status.HTTP_204_NO_CONTENT, dependencies=_CORRECT)
async def correct_pair(
    body: CorrectWorldRequest, db: DbSession, principal: CurrentPrincipal
) -> None:
    await _both_visible(db, principal, body.a, body.b)
    with _corrections():
        await correct(db, actor=principal, a=body.a, b=body.b, verdict=body.verdict)


@router.delete("/corrections", status_code=status.HTTP_204_NO_CONTENT, dependencies=_CORRECT)
async def withdraw_correction(
    db: DbSession, principal: CurrentPrincipal, a: uuid.UUID, b: uuid.UUID
) -> None:
    await _both_visible(db, principal, a, b)
    with _corrections():
        await withdraw(db, actor=principal, a=a, b=b)


async def _both_visible(
    db: AsyncSession, principal: CurrentPrincipal, a: uuid.UUID, b: uuid.UUID
) -> None:
    seen = await read.visible_refs(db, await _sight(db, principal), {a, b})
    if seen.keys() != {a, b}:
        raise _nothing()


@contextmanager
def _corrections() -> Iterator[None]:
    """Only once both sides were visible: each of these says something of them."""
    try:
        yield
    except LookupError:
        raise _nothing() from None
    except ValueError:
        # One record, or a company and a person.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"code": "not_comparable"}
        ) from None
    except MapBusy:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "try_again"}) from None
