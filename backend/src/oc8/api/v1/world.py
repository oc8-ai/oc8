"""The map of the records in connected systems. Switching a system on and off is
an administrator's, tenant-wide: it reads with a login of the organisation. What is
on it everybody sees by their own data rights (`world.read`), an administrator too.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import deque
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AfterValidator, AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import (
    CurrentPrincipal,
    DbSession,
    actor_with,
    holds_or_heads,
    require_departmental,
    require_permission,
    require_permission_or_heading,
)
from oc8.api.v1._serializers import approval_to_dto, resolve_approval_names
from oc8.authz.permissions import DEPARTMENT, MANAGE, VIEW, WORLD, WORLD_CORRECT, perm
from oc8.authz.scope import APPROVAL_VIEW
from oc8.data_rights.asker import Asker, subject_asker
from oc8.guardrails.setup_audit import at_once, take_within
from oc8.schemas.dto import (
    ApprovalDTO,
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
    WorldPreviewDTO,
    WorldQueriesDTO,
    WorldReadersDTO,
    WorldReadingAgentDTO,
    WorldRecordReadersDTO,
    WorldSourceDTO,
    WorldStateDTO,
    WorldSuggestedDTO,
    WorldSystemsDTO,
    WorldThingDTO,
    WorldWayDTO,
)
from oc8.schemas.requests import (
    ChangeWorldSourceRequest,
    CorrectWorldRequest,
    SwitchOnWorldSourceRequest,
)
from oc8.world import read
from oc8.world.joins import MapBusy, correct, withdraw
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

#: How many queries one person may send, each of which asks a system.
QUERIES_PER_WINDOW: Final = 20
QUERY_WINDOW_S: Final = 60.0
_queries: dict[uuid.UUID, deque[float]] = {}
#: How many questions that ask a system with a person's own login they may have open at
#: the same time.
QUESTIONS_AT_ONCE: Final = 3
#: Longer than any takes. After that the place of one whose process died is free.
QUESTION_LASTS_S: Final = 60.0
#: What a refused one is told to wait: most are answered by then.
_SOON_S: Final = 2

router = APIRouter(prefix="/world")
_MANAGE = [Depends(require_permission(perm(WORLD, MANAGE)))]
_VIEW = [Depends(require_permission(perm(WORLD, VIEW)))]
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


async def _sight(db: AsyncSession, principal: CurrentPrincipal) -> WorldSight:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    return await world_sight(db, asker=asker, agent=None, own_login=True)


@asynccontextmanager
async def _question(db: AsyncSession, principal: CurrentPrincipal) -> AsyncIterator[WorldSight]:
    """What the person sees, for one question. If it may ask a system with their own
    login it takes one of their places; there being none tells nothing of the map."""
    sight = await _sight(db, principal)
    if not sight.own:
        yield sight
        return
    key = f"oc8:world_questions:{sight.member_id}"
    places = at_once(key, name="map-question", most=QUESTIONS_AT_ONCE, lasts_s=QUESTION_LASTS_S)
    async with places as taken:
        if not taken:
            raise _too_many(_SOON_S)
        yield sight


def _too_many(wait_s: int) -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        {"code": "too_many_queries"},
        headers={"Retry-After": str(wait_s)},
    )


def _nothing(silent: Collection[str] = ()) -> HTTPException:
    """For what is hidden, what is not there and what does not hang together: which
    of them it is, is not said. `silent`: the systems that did not answer, so that there
    may be something all the same."""
    detail: dict[str, Any] = {"code": "nothing_to_see"}
    if silent:
        detail["silent"] = sorted(silent)
    return HTTPException(status.HTTP_404_NOT_FOUND, detail)


@router.get("/state", response_model=WorldStateDTO, dependencies=_VIEW)
async def show_state(request: Request, db: DbSession, principal: CurrentPrincipal) -> WorldStateDTO:
    """Asked for with every page of the app: nothing is counted, and no system asked."""
    try:
        may_correct = await holds_or_heads(request, db, principal, WORLD_CORRECT)
    except PermissionError:
        may_correct = False
    kinds = list[str]()
    if await db.scalar(select(m.WorldSource.id).limit(1)) is not None:
        kinds = sorted((await _sight(db, principal)).shows)
    return WorldStateDTO(on=bool(kinds), may_correct=may_correct, kinds=kinds)


@router.get("/search", response_model=WorldFoundDTO, dependencies=_VIEW)
async def search_things(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Annotated[Text, Query(min_length=1, max_length=200)],
    kinds: Kinds = [],  # noqa: B006
    limit: Annotated[int, Query(ge=1, le=read.MOST_FOUND)] = 20,
) -> WorldFoundDTO:
    async with _question(db, principal) as sight:
        found = await read.search(db, sight, q, kinds=kinds, limit=limit)
    return WorldFoundDTO.model_validate(found)


class _Paged:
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


def _links_of(principal: CurrentPrincipal, ref_id: uuid.UUID, kind: str) -> _Paged:
    return _Paged(principal, "links", ref_id, kind)


def _history_of(principal: CurrentPrincipal, ref_id: uuid.UUID) -> _Paged:
    return _Paged(principal, "history", ref_id)


@router.get("/things", response_model=WorldListedDTO, dependencies=_VIEW)
async def list_things(
    db: DbSession,
    principal: CurrentPrincipal,
    kind: Kind,
    is_open: Annotated[bool | None, Query(alias="open")] = None,
    cursor: Cursor = None,
    limit: Annotated[int, Query(ge=1, le=read.MOST_LISTED)] = read.MOST_LISTED,
) -> WorldListedDTO:
    paged = _Paged(principal, "things", kind, is_open)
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
        raise _nothing(sight.silent)
    cursors = {
        kind: _links_of(principal, ref_id, kind).cursor(place)
        for kind, place in thing.next_links.items()
    }
    history = _history_of(principal, ref_id).cursor(thing.next_history)
    answer = WorldThingDTO.model_validate(thing)
    waiting = await _waiting(request, db, principal, [record.ref_id for record in thing.records])
    more = {"link_cursors": cursors, "history_cursor": history, "waiting": waiting}
    return answer.model_copy(update=more)


async def _waiting(
    request: Request,
    db: AsyncSession,
    principal: CurrentPrincipal,
    refs: Collection[uuid.UUID],
) -> list[ApprovalDTO]:
    """The approvals at records the person sees, by the rules of `GET /approvals`."""
    actor = await actor_with(request, db, principal, APPROVAL_VIEW)
    if actor is None:
        return []
    cards = await waiting_at(db, refs, actor=actor)
    names = await resolve_approval_names(db, cards, reader=actor)
    return [approval_to_dto(card, names) for card in cards]


@router.get("/things/{ref_id}/readers", response_model=WorldReadersDTO, dependencies=_READERS)
async def list_readers(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> WorldReadersDTO:
    """Whom releases show the thing to. Managing them shows no record: of one that is hidden
    from the asker nothing is said."""
    async with _question(db, principal) as sight:
        found = await read.readers(db, sight, ref_id)
    if found is None:
        raise _nothing(sight.silent)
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
        found = await read.links(db, sight, ref_id, kind, after=after)
    if found is None:
        raise _nothing(sight.silent)
    answer = WorldLinksDTO.model_validate(found)
    return answer.model_copy(update={"cursor": paged.cursor(found.next)})


@router.get("/things/{ref_id}/history", response_model=WorldHistoryDTO, dependencies=_VIEW)
async def list_history(
    ref_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal, cursor: Cursor = None
) -> WorldHistoryDTO:
    paged = _history_of(principal, ref_id)
    after = paged.after(cursor)
    async with _question(db, principal) as sight:
        found = await read.history(db, sight, ref_id, after=after)
    if found is None:
        raise _nothing(sight.silent)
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
        raise _nothing(sight.silent)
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
        raise _nothing(found.silent)
    return WorldQueriesDTO.model_validate(found)


@router.post("/things/{ref_id}/queries/{key}", response_model=WorldAnswerDTO, dependencies=_VIEW)
async def ask_query(
    ref_id: uuid.UUID, key: str, db: DbSession, principal: CurrentPrincipal
) -> WorldAnswerDTO:
    asker = await subject_asker(db, principal.tenant_id, principal.subject)
    async with _question(db, principal):
        # The connection goes back to the pool: the count and the system may take their time.
        await db.commit()
        await _take_query(asker)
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
        raise _nothing(found.silent)
    return WorldAnswerDTO.model_validate(found)


async def _take_query(asker: Asker) -> None:
    """Count a query of the person, before anything is looked up: 429 tells nothing of
    what they asked about."""
    if asker.member_id is None:
        return  # who sees nothing asks no system
    wait = await take_within(
        f"oc8:world_queries:{asker.member_id}",
        _queries,
        asker.member_id,
        name="map-query",
        most=QUERIES_PER_WINDOW,
        window_s=QUERY_WINDOW_S,
    )
    if wait is not None:
        raise _too_many(wait)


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
        raise _nothing(sight.silent)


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
