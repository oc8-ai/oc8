"""The map of the records in connected systems. Switching a system on and off is
an administrator's, tenant-wide: it reads with a login of the organisation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.authz.permissions import MANAGE, WORLD, perm
from oc8.schemas.dto import (
    NamedDTO,
    WorldAreaPreviewDTO,
    WorldKindPreviewDTO,
    WorldPreviewDTO,
    WorldSourceDTO,
)
from oc8.schemas.requests import ChangeWorldSourceRequest, SwitchOnWorldSourceRequest
from oc8.world.preview import preview
from oc8.world.problems import WorldProblem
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
