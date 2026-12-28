"""The map of the records in connected systems. Switching a system on and off is
an administrator's, tenant-wide: it reads with a login of the organisation. What is
on it everybody sees by their own data rights (`world.read`), an administrator too.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AfterValidator, AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import (
    CurrentPrincipal,
    DbSession,
    actor_with,
    holds,
    holds_or_heads,
    require_departmental,
    require_permission,
    require_permission_or_heading,
    unguarded,
)
from oc8.authz.permissions import DEPARTMENT, MANAGE, VIEW, WORLD, WORLD_CORRECT, perm
from oc8.authz.scope import APPROVAL_VIEW
from oc8.data_rights.asker import subject_asker
from oc8.directory.read import switched_on
from oc8.schemas.dto import (
    NamedDTO,
    WorldAnswerDTO,
    WorldAreaPreviewDTO,
    WorldCardDTO,
    WorldChangesDTO,
    WorldFoundDTO,
    WorldHistoryDTO,
    WorldKindPreviewDTO,
    WorldLinksDTO,
    WorldListedDTO,
    WorldNoteDTO,
    WorldPreviewDTO,
    WorldQueriesDTO,
    WorldReadersDTO,
    WorldReadingAgentDTO,
    WorldRecordReadersDTO,
    WorldSharedNoteDTO,
    WorldSharedNotesDTO,
    WorldSourceDTO,
    WorldStateDTO,
    WorldSuggestedDTO,
    WorldSystemsDTO,
    WorldThingDTO,
    WorldWaitingDTO,
    WorldWayDTO,
)
from oc8.schemas.requests import (
    ChangeWorldSourceRequest,
    CorrectWorldRequest,
    SwitchOnWorldSourceRequest,
    WriteWorldNoteRequest,
)
from oc8.world import notes, read
from oc8.world.asking import (
    SOON_S,
    question_place,
    take_query,
)
from oc8.world.joins import MapBusy, correct, withdraw
from oc8.world.own.read import shows_any
from oc8.world.own.sources import has_any
from oc8.world.paging import Place, sealed, unsealed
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
from oc8.world.touches import waiting_at
from oc8.world.ways import Nothing, offered, run_query, system_map

router = APIRouter(prefix="/world")
_MANAGE = [Depends(require_permission(perm(WORLD, MANAGE)))]
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
#: What somebody wrote stays theirs to take back, whatever they may see by now.
_OWN_WORDS = [Depends(unguarded("one's own notes; anything else needs `world:view`, asked inside"))]
#: The heads of departments too, whether by role or by seat.
_CORRECT = [Depends(require_permission_or_heading(WORLD_CORRECT))]

#: Who may release data, or runs the map; neither is a right of a seat.
_READERS = [
    Depends(require_departmental(perm(WORLD, MANAGE), or_tenant_wide=perm(DEPARTMENT, MANAGE)))
]


def _storable(text: str) -> str:
    if "\0" in text:
        raise ValueError("no NUL character is possible")
    return text


def _as_utc(time: dt.datetime) -> dt.datetime:
    try:
        return time.astimezone(dt.UTC)
    except OverflowError:
        raise ValueError("no such time in UTC") from None


#: What the database cannot take is the asker's mistake.
Text = Annotated[str, AfterValidator(_storable)]
Kinds = Annotated[list[Text], Query(max_length=20)]
Kind = Annotated[Text, Query(min_length=1, max_length=40)]
#: What an answer gave to go on with.
Cursor = Annotated[str | None, Query(max_length=200)]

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


async def sight_of(db: AsyncSession, principal: CurrentPrincipal) -> WorldSight:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    return await world_sight(db, asker=asker, agent=None, own_login=True)


@asynccontextmanager
async def _question(
    db: AsyncSession, principal: CurrentPrincipal, *, heavy: bool = False
) -> AsyncIterator[WorldSight]:
    """What the person sees, for one question. `heavy`: as `question_place` has it."""
    sight = await sight_of(db, principal)
    async with question_place(sight, agent_id=None, heavy=heavy) as taken:
        if not taken:
            raise too_many(SOON_S)
        yield sight


def too_many(wait_s: int) -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        {"code": "too_many_queries"},
        headers={"Retry-After": str(wait_s)},
    )


def nothing(silent: Collection[str] = ()) -> HTTPException:
    """For what is hidden, what is not there and what does not hang together: which
    of them it is, is not said. `silent`: the systems that did not answer, so that there
    may be something all the same."""
    detail: dict[str, Any] = {"code": "nothing_to_see"}
    if silent:
        detail["silent"] = sorted(silent)
    return HTTPException(status.HTTP_404_NOT_FOUND, detail)


@router.get(
    "/state",
    response_model=WorldStateDTO,
    dependencies=[Depends(unguarded("says of the map only what `world:view` opens to the caller"))],
)
async def show_state(request: Request, db: DbSession, principal: CurrentPrincipal) -> WorldStateDTO:
    """Asked for with every page of the app: nothing is counted, and no system asked."""
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    member_id, own = asker.member_id, False
    # As in `world_own`: a token that is not a person's has nothing of its own.
    if member_id is not None and principal.kind == "operator":
        own = await has_any(db, tenant_id=principal.tenant_id, member_id=member_id)
    if not await holds(request, db, principal, perm(WORLD, VIEW)):
        return WorldStateDTO(
            on=False, may_correct=False, kinds=[], open_kinds=[], own=own, directory=False
        )
    may_correct = await _may_correct(request, db, principal)
    kinds, open_kinds = list[str](), list[str]()
    if await db.scalar(select(m.WorldSource.id).limit(1)) is not None:
        sight = await world_sight(db, asker=asker, agent=None, own_login=True)
        kinds, open_kinds = sorted(sight.shows), sorted(sight.can_be_open)
    return WorldStateDTO(
        on=bool(kinds),
        may_correct=may_correct,
        kinds=kinds,
        open_kinds=open_kinds,
        own=own,
        directory=await switched_on(db, principal.tenant_id),
    )


async def _may_correct(request: Request, db: AsyncSession, principal: CurrentPrincipal) -> bool:
    try:
        return await holds_or_heads(request, db, principal, WORLD_CORRECT)
    except PermissionError:
        return False


@router.get("/search", response_model=WorldFoundDTO, dependencies=_VIEW)
async def search_things(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Annotated[Text, Query(min_length=1, max_length=200)],
    kinds: Kinds = [],  # noqa: B006
    is_open: Annotated[bool | None, Query(alias="open")] = None,
    limit: Annotated[int, Query(ge=1, le=read.MOST_FOUND)] = 20,
) -> WorldFoundDTO:
    async with _question(db, principal) as sight:
        found = await read.search(db, sight, q, kinds=kinds, is_open=is_open, limit=limit)
    return WorldFoundDTO.model_validate(found)


class Paged:
    """The cursors of one list, for the person who asks and nobody else."""

    def __init__(self, principal: CurrentPrincipal, *question: object) -> None:
        self._question = principal.tenant_id, principal.subject, *question

    def after(self, cursor: str | None) -> Place | None:
        """Refused before anything is looked up: that tells nothing of the map."""
        if cursor is None:
            return None
        try:
            return unsealed(cursor, self._question)
        except ValueError:
            code = status.HTTP_422_UNPROCESSABLE_ENTITY
            raise HTTPException(code, {"code": "bad_cursor"}) from None

    def cursor(self, place: Place | None) -> str | None:
        return sealed(place, self._question) if place is not None else None


def _links_of(principal: CurrentPrincipal, ref_id: uuid.UUID, kind: str) -> Paged:
    return Paged(principal, "links", ref_id, kind)


def _history_of(principal: CurrentPrincipal, ref_id: uuid.UUID) -> Paged:
    return Paged(principal, "history", ref_id)


@router.get("/things", response_model=WorldListedDTO, dependencies=_VIEW)
async def list_things(
    db: DbSession,
    principal: CurrentPrincipal,
    kind: Kind,
    is_open: Annotated[bool | None, Query(alias="open")] = None,
    cursor: Cursor = None,
    limit: Annotated[int, Query(ge=1, le=read.MOST_LISTED)] = read.MOST_LISTED,
) -> WorldListedDTO:
    paged = Paged(principal, "things", kind, is_open)
    after = paged.after(cursor)
    async with _question(db, principal) as sight:
        found = await read.things(db, sight, kind, is_open=is_open, after=after, limit=limit)
    answer = WorldListedDTO.model_validate(found)
    return answer.model_copy(update={"cursor": paged.cursor(found.next)})


@router.get("/things/{ref_id}", response_model=WorldThingDTO, dependencies=_VIEW)
async def view_thing(
    ref_id: uuid.UUID, request: Request, db: DbSession, principal: CurrentPrincipal
) -> WorldThingDTO:
    async with _question(db, principal) as sight:
        thing = await read.view(db, sight, ref_id)
    if thing is None:
        raise nothing(sight.silent)
    cursors = {
        kind: _links_of(principal, ref_id, kind).cursor(place)
        for kind, place in thing.next_links.items()
    }
    history = _history_of(principal, ref_id).cursor(thing.next_history)
    answer = WorldThingDTO.model_validate(thing)
    refs = [record.ref_id for record in thing.records]
    waiting, more_waiting = await _waiting(request, db, principal, refs)
    may_correct = await _may_correct(request, db, principal)
    for_them = await notes.for_member(db, [one.id for one in thing.notes], sight.member_id)
    more = {
        "link_cursors": cursors,
        "notes": [_note(one, may_correct or one.id in for_them) for one in thing.notes],
        "history_cursor": history,
        "waiting": waiting,
        "more_waiting": more_waiting,
    }
    return answer.model_copy(update=more)


def _note(one: read.Note, may_delete: bool = False) -> WorldNoteDTO:
    told = WorldNoteDTO.model_validate(one)
    return told.model_copy(update={"may_delete": one.mine or may_delete})


@router.post(
    "/things/{ref_id}/notes",
    response_model=WorldNoteDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=_VIEW,
)
async def write_note(
    ref_id: uuid.UUID, body: WriteWorldNoteRequest, db: DbSession, principal: CurrentPrincipal
) -> WorldNoteDTO:
    """At this record of the thing: whoever sees it sees the note. `sharedFrom` is for the
    person alone, and only if they have such an entry of their own now."""
    try:
        words = notes.cleaned(body.text)
    except ValueError as exc:
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
        raise HTTPException(code, {"code": "bad_note", "message": f"A note {exc}."}) from None
    async with _question(db, principal) as sight:
        if sight.member_id is None:
            raise nothing()
        if (wait := await notes.take_place(sight.member_id)) is not None:
            raise too_many(wait)
        kind = body.shared_from
        # Before the record: what is said then has nothing to do with it.
        if kind is not None and not await shows_any(db, sight, kind):
            whose = {"tenant_id": principal.tenant_id, "member_id": sight.member_id}
            # Nothing is connected, or nothing of this kind is there just now.
            why = "no_own_entry" if await has_any(db, **whose) else "no_own_source"
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": why})
        at = await read.spot(db, sight, ref_id)
        if at is None:
            raise nothing(sight.silent)
        made = await notes.write(
            db, at.name, words, actor=principal, member_id=sight.member_id, shared_from=kind
        )
        return _note(await read.as_note(db, sight, made, at))


@router.get("/notes/mine", response_model=WorldSharedNotesDTO, dependencies=_OWN_WORDS)
async def list_shared_notes(
    request: Request, db: DbSession, principal: CurrentPrincipal, cursor: Cursor = None
) -> WorldSharedNotesDTO:
    """What the signed-in person shared out of their own appointments, mails and chats. No
    route tells it of anybody else. Without `world:view` it names no record."""
    if principal.kind != "operator":
        raise nothing()
    with_map = await holds(request, db, principal, perm(WORLD, VIEW))
    paged = Paged(principal, "shared")
    after = paged.after(cursor)
    async with _question(db, principal) as sight:
        if sight.member_id is None:
            return WorldSharedNotesDTO(notes=[])
        found = await read.shared_notes(db, sight, after=after, with_map=with_map)
    return WorldSharedNotesDTO(
        notes=[WorldSharedNoteDTO.model_validate(one) for one in found.notes],
        cursor=paged.cursor(found.next),
    )


@router.delete("/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_OWN_WORDS)
async def remove_note(
    note_id: uuid.UUID, request: Request, db: DbSession, principal: CurrentPrincipal
) -> None:
    """One's own always. Another's needs `world:view` and the right to it: without the
    former it is answered as one that is not there."""
    if principal.kind != "operator":
        raise nothing()
    # Without a question's place: it asks no system, and one's own never has to wait.
    theirs = await notes.own(db, await sight_of(db, principal), note_id)
    if theirs is not None:
        await notes.remove(db, theirs, actor=principal)
        return
    if not await holds(request, db, principal, perm(WORLD, VIEW)):
        raise nothing()
    async with _question(db, principal) as sight:
        found = await read.note(db, sight, note_id)
    if found is None:
        raise nothing(sight.silent)
    stored, told = found
    if not (
        await _may_correct(request, db, principal)
        or await notes.for_member(db, [told.id], sight.member_id)
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"code": "not_yours"})
    await notes.remove(db, stored, actor=principal)


async def _waiting(
    request: Request,
    db: AsyncSession,
    principal: CurrentPrincipal,
    refs: Collection[uuid.UUID],
) -> tuple[list[WorldWaitingDTO], bool]:
    """The approvals at records the person sees, by the rules of `GET /approvals`."""
    actor = await actor_with(request, db, principal, APPROVAL_VIEW)
    if actor is None:
        return [], False
    waiting, more = await waiting_at(db, refs, actor=actor)
    return [WorldWaitingDTO.model_validate(one) for one in waiting], more


@router.get("/things/{ref_id}/readers", response_model=WorldReadersDTO, dependencies=_READERS)
async def list_readers(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> WorldReadersDTO:
    """Whom releases show the thing to. Managing them shows no record: of one that is hidden
    from the asker nothing is said."""
    async with _question(db, principal) as sight:
        found = await read.readers(db, sight, ref_id)
    if found is None:
        raise nothing(sight.silent)
    return WorldReadersDTO(
        records=[
            WorldRecordReadersDTO(
                record=WorldCardDTO.model_validate(card),
                departments=[_named(row) for row in to.departments],
                agents=[
                    WorldReadingAgentDTO(
                        id=agent.id,
                        name=agent.name,
                        departments=[_named(row) for row in teams],
                        outside=outside,
                    )
                    for agent, teams, outside in to.agents
                ],
            )
            for card, to in found
        ]
    )


def _named(row: m.Department) -> NamedDTO:
    return NamedDTO(id=row.id, name=row.name)


@router.get("/things/{ref_id}/links", response_model=WorldLinksDTO, dependencies=_VIEW)
async def list_links(
    ref_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    kind: Kind,
    cursor: Cursor = None,
) -> WorldLinksDTO:
    """The records of a kind that are linked to the thing, twenty a page."""
    paged = _links_of(principal, ref_id, kind)
    after = paged.after(cursor)
    async with _question(db, principal) as sight:
        found = await read.links(db, sight, ref_id, [kind], most=read.MOST_LINKED, after=after)
    if found is None:
        raise nothing(sight.silent)
    answer = WorldLinksDTO.model_validate(found)
    return answer.model_copy(update={"cursor": paged.cursor(found.next_links.get(kind))})


@router.get("/things/{ref_id}/history", response_model=WorldHistoryDTO, dependencies=_VIEW)
async def list_history(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal, cursor: Cursor = None
) -> WorldHistoryDTO:
    paged = _history_of(principal, ref_id)
    after = paged.after(cursor)
    async with _question(db, principal) as sight:
        found = await read.history(db, sight, ref_id, after=after)
    if found is None:
        raise nothing(sight.silent)
    answer = WorldHistoryDTO.model_validate(found)
    return answer.model_copy(update={"cursor": paged.cursor(found.next)})


@router.get("/path", response_model=WorldWayDTO, dependencies=_VIEW)
async def find_path(
    db: DbSession,
    principal: CurrentPrincipal,
    a: uuid.UUID,
    b: uuid.UUID,
    steps: Annotated[int, Query(ge=1, le=read.MOST_STEPS)] = read.MOST_STEPS,
) -> WorldWayDTO:
    async with _question(db, principal) as sight:
        found = await read.path(db, sight, a, b, steps=steps)
    if found is None:
        raise nothing(sight.silent)
    return WorldWayDTO.model_validate(found)


@router.get("/changes", response_model=WorldChangesDTO, dependencies=_VIEW)
async def list_changes(
    db: DbSession,
    principal: CurrentPrincipal,
    since: Annotated[AwareDatetime, AfterValidator(_as_utc)],
    kinds: Kinds = [],  # noqa: B006
    limit: Annotated[int, Query(ge=1, le=read.MOST_CHANGES)] = 50,
) -> WorldChangesDTO:
    async with _question(db, principal) as sight:
        found = await read.changes(db, sight, since, kinds=kinds, limit=limit)
    return WorldChangesDTO.model_validate(found)


@router.get("/suggestions", response_model=WorldSuggestedDTO, dependencies=_VIEW)
async def list_suggestions(db: DbSession, principal: CurrentPrincipal) -> WorldSuggestedDTO:
    async with _question(db, principal) as sight:
        found = await read.suggestions(db, sight)
    return WorldSuggestedDTO.model_validate(found)


@router.get("/systems", response_model=WorldSystemsDTO, dependencies=_VIEW)
async def list_systems(db: DbSession, principal: CurrentPrincipal) -> WorldSystemsDTO:
    """The connected systems the person can read live, and what each can hold. Where
    `byOwnLogin` is set their own login decides, and may open less than is listed: no
    system is asked. One that is missing may exist all the same."""
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    found = await system_map(db, asker=asker, agent=None, run=None, own_login=True)
    return WorldSystemsDTO.model_validate(found)


@router.get("/things/{ref_id}/queries", response_model=WorldQueriesDTO, dependencies=_VIEW)
async def list_queries(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> WorldQueriesDTO:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    async with _question(db, principal):
        found = await offered(
            db, asker=asker, agent=None, run=None, own_login=True, grant=None, ref_id=ref_id
        )
    if isinstance(found, Nothing):
        raise nothing(found.silent)
    return WorldQueriesDTO.model_validate(found)


@router.post("/things/{ref_id}/queries/{key}", response_model=WorldAnswerDTO, dependencies=_VIEW)
async def ask_query(
    ref_id: uuid.UUID, key: str, db: DbSession, principal: CurrentPrincipal
) -> WorldAnswerDTO:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    async with _question(db, principal):
        # The connection goes back to the pool: the count and the system may take their time.
        await db.commit()
        wait = await take_query(asker, agent_id=None)
        if wait is not None:
            raise too_many(wait)
        found = await run_query(
            principal.tenant_id,
            asker=asker,
            agent=None,
            run=None,
            own_login=True,
            grant=None,
            ref_id=ref_id,
            key=key,
        )
    if isinstance(found, Nothing):
        raise nothing(found.silent)
    return WorldAnswerDTO.model_validate(found)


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
    async with _question(db, principal) as sight:
        seen = await read.visible_refs(db, sight, {a, b})
    if seen.keys() != {a, b}:
        raise nothing(sight.silent)


@contextmanager
def _corrections() -> Iterator[None]:
    """Only once both sides were visible: each of these says something of them."""
    try:
        yield
    except LookupError:
        raise nothing() from None
    except ValueError:
        # One record, or a company and a person.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"code": "not_comparable"}
        ) from None
    except MapBusy:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "try_again"}) from None
