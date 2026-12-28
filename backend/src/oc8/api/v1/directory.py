"""Who's who. Whoever sees the map sees name, department and job title of everybody
(`directory.read`); switching it on, typing and hiding is for who manages the members.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.api.v1.world import Text, nothing
from oc8.authz.permissions import MANAGE, MEMBER, VIEW, WORLD, perm
from oc8.directory import read, source, store
from oc8.schemas.dto import (
    ColleagueDTO,
    ColleaguesDTO,
    DirectoryEntriesDTO,
    DirectoryEntryDTO,
    DirectorySettingsDTO,
    DirectorySourceDTO,
)
from oc8.schemas.requests import (
    AcceptDirectoryReadingRequest,
    AddDirectoryEntryRequest,
    ChangeDirectoryEntryRequest,
    DirectorySettingsRequest,
)

router = APIRouter(prefix="/directory")
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
_MANAGE = [Depends(require_permission(perm(MEMBER, MANAGE)))]

#: Long enough for one that holds the longest name.
Cursor = Annotated[str | None, Query(max_length=2000)]
Search = Annotated[Text, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=read.MOST_PEOPLE)]
_PAGE: Final = 50


@contextmanager
def _problems() -> Iterator[None]:
    try:
        yield
    except store.Fetched:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "fetched"}) from None
    except store.MemberHasEntry:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "member_has_entry"}) from None
    except store.UnknownMember:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "unknown_member"}
        ) from None


def _bad_cursor() -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "bad_cursor"})


@router.get("", response_model=ColleaguesDTO, dependencies=_VIEW)
async def list_colleagues(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Search = "",
    cursor: Cursor = None,
    limit: Limit = _PAGE,
) -> ColleaguesDTO:
    if not await read.switched_on(db, principal.tenant_id):
        raise nothing()
    try:
        found = await read.people(db, text=q, after=cursor, limit=limit)
    except ValueError:
        raise _bad_cursor() from None
    return ColleaguesDTO(
        items=[ColleagueDTO.model_validate(one) for one in found.items], cursor=found.next
    )


@router.get("/settings", response_model=DirectorySettingsDTO, dependencies=_MANAGE)
async def show_directory_settings(
    db: DbSession, principal: CurrentPrincipal
) -> DirectorySettingsDTO:
    return await _settings(db, principal.tenant_id)


@router.put("/settings", response_model=DirectorySettingsDTO, dependencies=_MANAGE)
async def change_directory_settings(
    body: DirectorySettingsRequest, db: DbSession, principal: CurrentPrincipal
) -> DirectorySettingsDTO:
    if not await source.switch(db, principal, on=body.enabled):
        raise nothing()
    told = await _settings(db, principal.tenant_id)
    await db.commit()
    return told


@router.post("/read", response_model=DirectorySettingsDTO, dependencies=_MANAGE)
async def read_directory_now(db: DbSession, principal: CurrentPrincipal) -> DirectorySettingsDTO:
    """Soon: the scheduler reads it, not this request."""
    if not await source.ask_to_read(db, principal.tenant_id, now=_now()):
        raise nothing()
    told = await _settings(db, principal.tenant_id)
    await db.commit()
    return told


@router.post("/accept", response_model=DirectorySettingsDTO, dependencies=_MANAGE)
async def accept_directory_reading(
    body: AcceptDirectoryReadingRequest, db: DbSession, principal: CurrentPrincipal
) -> DirectorySettingsDTO:
    """That so many fewer people are there now is right. It is read once more, and taken
    over if it has at least as many as were seen."""
    if not await source.accept(db, principal, found=body.found, now=_now()):
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "nothing_to_accept"})
    told = await _settings(db, principal.tenant_id)
    await db.commit()
    return told


@router.get("/entries", response_model=DirectoryEntriesDTO, dependencies=_MANAGE)
async def list_directory_entries(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Search = "",
    cursor: Cursor = None,
    limit: Limit = _PAGE,
    hidden: bool | None = None,
) -> DirectoryEntriesDTO:
    """Also while the directory is off, to fill it before. What was typed and fetched as it
    is, not put together: which of them are one person is not said here. `hidden=true`: only
    the hidden ones, `false`: only the others."""
    try:
        found = await store.entries(
            db, principal.tenant_id, text=q, after=cursor, limit=limit, hidden=hidden
        )
    except ValueError:
        raise _bad_cursor() from None
    return DirectoryEntriesDTO(items=[_entry(one) for one in found.items], cursor=found.next)


@router.post(
    "/entries",
    response_model=DirectoryEntryDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=_MANAGE,
)
async def add_directory_entry(
    body: AddDirectoryEntryRequest, db: DbSession, principal: CurrentPrincipal
) -> DirectoryEntryDTO:
    with _problems():
        row = await store.add(db, principal, _typed(body))
    await db.commit()
    return _entry(row)


@router.patch("/entries/{entry_id}", response_model=DirectoryEntryDTO, dependencies=_MANAGE)
async def change_directory_entry(
    entry_id: uuid.UUID,
    body: ChangeDirectoryEntryRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> DirectoryEntryDTO:
    with _problems():
        row = await store.change(db, principal, entry_id, _typed(body))
    if row is None:
        raise nothing()
    await db.commit()
    return _entry(row)


@router.delete("/entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_MANAGE)
async def remove_directory_entry(
    entry_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> None:
    with _problems():
        if not await store.remove(db, principal, entry_id):
            raise nothing()
    await db.commit()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _settings(db: AsyncSession, tenant_id: uuid.UUID) -> DirectorySettingsDTO:
    found = await source.status(db, tenant_id, now=_now())
    return DirectorySettingsDTO(
        enabled=await read.switched_on(db, tenant_id),
        source=DirectorySourceDTO.model_validate(found) if found is not None else None,
    )


def _typed(body: AddDirectoryEntryRequest | ChangeDirectoryEntryRequest) -> dict[str, Any]:
    return {name: getattr(body, name) for name in store.TYPED if name in body.model_fields_set}


def _entry(row: store.Entry) -> DirectoryEntryDTO:
    return DirectoryEntryDTO(
        id=row.id,
        name=row.name,
        department=row.department,
        job_title=row.job_title,
        hidden=row.hidden,
        source="hand" if row.source == store.HAND else "fetched",
    )
