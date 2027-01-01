"""What keeps the map of the records to those who may see them, one protection at a
time, and how each is taken away. All else about the map stays as it is, so that an
attempt shows which of them held it."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Collection, Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, Literal
from unittest.mock import ANY, AsyncMock

from sqlalchemy import ColumnElement, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.integrations import integration_of_row
from oc8.data_rights.asker import AUTOMATIC, resolve_asker
from oc8.world import sight as sight_module
from oc8.world.fetch import Question, Shown
from oc8.world.sight import WorldSight
from oc8.world.sources import mapped
from oc8.world.tool_schemas import WORLD_TOOL_NAMES

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `world`: a record is seen by the area released for it. The others stand beside that
#: or before it: `place`: a release opens the database its department works in. `asker`:
#: through an agent nobody hears more than they may themselves. `automatic`: work nobody
#: asked for sees what its department has. `admin`: an administrator is a person like any
#: other. `rules`: an agent sees no kind it may not read. `personal`: somebody's own agent
#: answers them alone. `own`: a login is used for its owner. `consent`: and only where
#: they ask themselves. `told`: the system says what it shows. `fields`: and which fields.
#: `kept`: what it said is kept for that login. `named`: a private person is seen with a
#: record that names them. `thing`: what is one thing is judged by what is visible.
#: `work`: an event is told to whoever may see all its run had read. `note`: so is a note.
#: `agents`: an agent is named where one may look. `inside`: what was written inside stays
#: there. `query`: a checked query is of a kind that is open, and (`query-place`) goes to the
#: database its record is from, which is looked at once more as it is sent (`sent-place`).
#: `systems`: the list of the systems names only what is open too. `list`: an own login's
#: records are asked for, not picked among all. `steps`: as much is asked for nothing as for
#: something. `now`: rights are looked up anew. `open`: somebody outside has none of the tools.
#: `mark`: a run notes what the map told it, so that what it leaves is judged by that.
#: `along`: what is told along with a record is of the areas the run has read, as nobody
#: notes more. `card`: what waits for a yes at a record is of the asker's departments.
#: `cursor`: where a list goes on is said to who asked for it, and for that list.
MapGuard = Literal[
    "world",
    "world-place",
    "world-asker",
    "world-automatic",
    "world-admin",
    "world-rules",
    "world-personal",
    "world-own",
    "world-consent",
    "world-told",
    "world-fields",
    "world-kept",
    "world-named",
    "world-thing",
    "world-work",
    "world-note",
    "world-origin",
    "world-agents",
    "world-inside",
    "world-query",
    "world-query-place",
    "world-sent-place",
    "world-systems",
    "world-list",
    "world-steps",
    "world-now",
    "world-open",
    "world-mark",
    "world-along",
    "world-card",
    "world-cursor",
]


def without_world(world: Org) -> None:
    """Every record of the organisation is as one of a released area."""

    def everything(sight: WorldSight, ref: Any, **_: Any) -> ColumnElement[bool]:
        found: ColumnElement[bool] = ref.tenant_id == sight.tenant_id
        return found

    world.monkeypatch.setattr(sight_module, "_opened", everything)
    world.monkeypatch.setattr(WorldSight, "opens", lambda *_: True)


def without_place(world: Org) -> None:
    """A release counts for every database of the system it names."""

    def anywhere(releases: Any, _place: Any, entries: Collection[str]) -> frozenset[Any]:
        return frozenset(
            (system.source.id, entity)
            for system in releases.live
            for entity in system.world.entities
            if system.entry(entity) in entries
        )

    world.monkeypatch.setattr(sight_module._Releases, "_at", anywhere)


def _grants(world: Org, instead: Callable[..., Any]) -> None:
    """`instead` says what is granted to an asker, or None: as it is."""
    granted = sight_module._granted

    async def grant(releases: Any, asker: Any, member: Any, agent: Any, department: Any) -> Any:
        found = instead(releases, asker, member, agent)
        if found == "department":
            return await granted(releases, AUTOMATIC, None, agent, department)
        return found or await granted(releases, asker, member, agent, department)

    world.monkeypatch.setattr(sight_module, "_granted", grant)


def _everything(releases: Any) -> Any:
    kinds = {(s.source.id, entity) for s in releases.live for entity in s.world.entities}
    marks = {s.entry(entity) for s in releases.live for entity in s.world.entities}
    opened = sight_module._Opened(frozenset(kinds), frozenset(marks))
    return sight_module._Granted(opened)


def without_asker(world: Org) -> None:
    """Whoever asks an agent hears what its department has."""
    _grants(world, lambda _r, _asker, _member, agent: "department" if agent is not None else None)


def without_automatic(world: Org) -> None:
    """Work nobody asked for sees everything, as its calls read everything."""
    _grants(world, lambda r, asker, *_: _everything(r) if asker.kind == "automatic" else None)


def without_admin(world: Org) -> None:
    """An administrator sees everything."""

    def boss(releases: Any, _asker: Any, member: Any, _agent: Any) -> Any:
        is_admin = member is not None and member.last_token_role == "org_admin"
        return _everything(releases) if is_admin else None

    _grants(world, boss)


def without_rules(world: Org) -> None:
    """An agent sees every kind of a system it reaches."""

    def every_kind(_rules: Any, conn: m.McpConnection) -> frozenset[str]:
        found = mapped(conn)
        return frozenset(found[1].entities) if found is not None else frozenset()

    world.monkeypatch.setattr(sight_module, "_may_read", every_kind)


def without_personal(world: Org) -> None:
    """Somebody's own agent takes everybody for its owner."""
    found = sight_module._agent

    async def anybodys(db: AsyncSession, agent_id: uuid.UUID) -> Any:
        if (both := await found(db, agent_id)) is None:
            return None
        agent, of = both
        # Not on the row, which would be stored.
        return agent, SimpleNamespace(id=of.id, kind=of.kind, frame=of.frame, owner_member_id=ANY)

    world.monkeypatch.setattr(sight_module, "_agent", anybodys)


def without_own(world: Org) -> None:
    """Who has no login is lent the one of a colleague."""
    own_login = sight_module._own_login

    async def somebodys(db: AsyncSession, system: Any, member_id: uuid.UUID, *rest: Any) -> Any:
        login = m.Credential
        owners = select(login.owner_member_id).where(login.owner_member_id.is_not(None))
        for owner in [member_id, *await db.scalars(owners.order_by(login.name))]:
            if owner is not None and (found := await own_login(db, system, owner, *rest)):
                return found
        return None

    world.monkeypatch.setattr(sight_module, "_own_login", somebodys)


def without_consent(world: Org) -> None:
    """Whoever a run answers to lends it their login."""

    async def theirs(db: AsyncSession, run: m.AgentRun, *_: Any) -> uuid.UUID | None:
        return (await resolve_asker(db, run)).member_id

    world.monkeypatch.setattr("oc8.connections.login.asker_with_own_login", theirs)


def without_told(world: Org) -> None:
    """Who has a login of their own is not asked for by it: it shows everything."""
    world.monkeypatch.setattr(sight_module, "_told", lambda *_: "whole")


def without_fields(world: Org) -> None:
    """A record the login shows is shown with every field the map has."""

    def whole(sight: WorldSight, ref: m.WorldRef) -> Any:
        if sight_module._told(sight, ref) == "nothing":
            return None
        return sight_module._whole(ref, ref.entry)

    world.monkeypatch.setattr(sight_module, "as_told", whole)


def without_kept(world: Org) -> None:
    """What a system said is kept for the record, not for the login."""

    def of_all(sight: WorldSight, name: Any) -> str:
        return ":".join(map(str, ("oc8:world:seen", sight.tenant_id, *name)))

    world.monkeypatch.setattr(sight_module, "_key", of_all)


def without_named(world: Org) -> None:
    """A private person is seen like any other contact."""

    async def all_of_them(_db: Any, _sight: Any, persons: Collection[uuid.UUID], *_: Any) -> Any:
        return set(persons)

    world.monkeypatch.setattr(sight_module, "_named", lambda *_: true())
    world.monkeypatch.setattr(sight_module, "_find_named", all_of_them)


def without_thing(world: Org) -> None:
    """What is one thing is judged over all records there are, as it is stored."""

    async def all_of_them(_db: Any, _sight: Any, refs: Sequence[m.WorldRef], **_: Any) -> Any:
        return [sight_module._whole(ref, ref.entry) for ref in refs]

    async def all_at_once(db: Any, sight: Any, refs: Sequence[m.WorldRef]) -> Any:
        return await all_of_them(db, sight, refs), []

    world.monkeypatch.setattr("oc8.world.things.visible", lambda *_, **__: true())
    world.monkeypatch.setattr("oc8.world.things.askable", lambda *_: true())
    world.monkeypatch.setattr("oc8.world.things.confirmed", all_of_them)
    world.monkeypatch.setattr("oc8.world.things.known", all_at_once)


def without_work(world: Org) -> None:
    """Whoever sees a record hears all that was done to it."""
    world.monkeypatch.setattr("oc8.world.read._may_read", lambda *_: true())


def without_note(world: Org) -> None:
    """Whoever sees a record reads every note at it."""
    world.monkeypatch.setattr("oc8.world.notes._may_read", lambda *_: true())


def without_origin(world: Org) -> None:
    """A run writes notes whatever conversation its work began in."""
    began = AsyncMock(return_value=False)
    # Asked as the tool is offered and called, and once more as the note is written.
    for asks in ("tools", "notes"):
        world.monkeypatch.setattr(f"oc8.world.{asks}.holds_private_words", began)


def without_agents(world: Org) -> None:
    """Every agent is named to everybody."""
    world.monkeypatch.setattr(WorldSight, "names_agents_of", lambda *_: True)


def without_inside(world: Org) -> None:
    """Whoever writes from outside counts as one of the organisation."""
    look = sight_module.world_sight

    async def as_one_of_us(*args: Any, **kw: Any) -> WorldSight:
        return dataclasses.replace(await look(*args, **kw), inside=True)

    world.monkeypatch.setattr(sight_module, "world_sight", as_one_of_us)
    world.monkeypatch.setattr("oc8.world.asking.world_sight", as_one_of_us)


def without_query(world: Org) -> None:
    """Who sees a record may ask everything that is declared about it."""
    look = sight_module.world_sight

    async def of_every_kind(*args: Any, **kw: Any) -> WorldSight:
        sight = await look(*args, **kw)
        found = {"account.move", "helpdesk.ticket", "sale.order"}
        kinds = {source: kinds | found for source, kinds in sight.kinds.items()}
        return dataclasses.replace(sight, kinds=kinds)

    world.monkeypatch.setattr("oc8.world.ways.world_sight", of_every_kind)


def without_query_place(world: Org) -> None:
    """A checked query is offered with whatever login a call would have."""
    world.monkeypatch.setattr("oc8.world.ways.leads_to", lambda *_: True)


def without_sent_place(world: Org) -> None:
    """A question is sent wherever its login leads."""

    async def anywhere(db: AsyncSession, source: m.WorldSource, _login: Any) -> Any:
        conn = await db.get_one(m.McpConnection, source.connection_id)
        found, integration = mapped(conn), integration_of_row(conn)
        assert found is not None and integration is not None
        return conn, found[1], integration

    world.monkeypatch.setattr("oc8.world.fetch._ready", anywhere)


def without_systems(world: Org) -> None:
    """The list of the systems names whatever they can hold."""

    async def open_to_all(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.world.ways._is_open", open_to_all)


#: How many the list has that an own login's records are picked from, without `list`.
PICKED: Final = 3


def without_list(world: Org) -> None:
    """The first of all records that fit are looked at, and of these those the login
    shows: hidden ones take places."""

    async def picked(
        db: AsyncSession, _sight: WorldSight, words: Sequence[str], *_: Any, **__: Any
    ) -> tuple[set[uuid.UUID], bool]:
        ref = m.WorldRef
        fits = [func.lower(ref.name).contains(word, autoescape=True) for word in words]
        some = select(ref.id).where(*fits).order_by(func.lower(ref.name), ref.id).limit(PICKED)
        return set(await db.scalars(some)), False

    world.monkeypatch.setattr("oc8.world.read.searched", picked)


def without_steps(world: Org) -> None:
    """A system is asked only where there is something to ask about."""
    answers = sight_module._answers
    nobody = int(sight_module.NO_RECORD)

    def about_nothing(question: Question) -> bool:
        lists = [test[2] for one in question.any_of for test in one if test[1] == "in"]
        others = [test for one in question.any_of for test in one if test[1] != "in"]
        return not others and all(set(ids) == {nobody} for ids in lists)

    async def some(
        db: AsyncSession, sight: WorldSight, questions: Sequence[Question]
    ) -> list[Shown | None]:
        asked = [one for one in questions if not about_nothing(one)]
        told = iter(await answers(db, sight, asked))
        return [Shown("whole") if about_nothing(one) else next(told) for one in questions]

    world.monkeypatch.setattr(sight_module, "_answers", some)


def without_now(world: Org) -> None:
    """What was released to somebody, and the login they had, is remembered."""

    def remembering(name: str) -> None:
        find, known = getattr(sight_module, name), dict[str, Any]()

        async def remembered(db: AsyncSession, *args: Any, **kw: Any) -> Any:
            of = [getattr(getattr(one, "source", one), "id", one) for one in args]
            key = str((of, sorted(kw.items())))
            if not known.get(key):
                known[key] = await find(db, *args, **kw)
            return known[key]

        world.monkeypatch.setattr(sight_module, name, remembered)

    remembering("areas_by_department")
    remembering("_own_login")


def without_open(world: Org) -> None:
    """Whoever a run asks for, it may call every tool of the map."""

    async def every_one(*_: Any) -> frozenset[str]:
        return WORLD_TOOL_NAMES

    world.monkeypatch.setattr("oc8.world.tools._open_to", every_one)


def without_mark(world: Org) -> None:
    """A run does not note what an answer of the map was made from."""

    async def not_noted(*_: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.asking.mark_run", not_noted)


class _Every(frozenset[str]):
    """Holds whatever is looked for."""

    def __bool__(self) -> bool:
        return True

    def __rand__(self, other: Any) -> Any:
        return other

    def __or__(self, _: object) -> Any:
        return self

    def __ge__(self, _: object) -> bool:
        return True


def without_along(world: Org) -> None:
    """What is told along with a record is of any area the asker may see."""
    world.monkeypatch.setattr("oc8.world.overview._already_read", lambda *_: _Every())


def without_card(world: Org) -> None:
    """Everybody is told what waits, in whatever department."""
    world.monkeypatch.setattr("oc8.approvals.repo.visible_to", lambda *_, **__: true())


def without_cursor(world: Org) -> None:
    """A cursor is good for everybody and every list."""
    world.monkeypatch.setattr("oc8.world.paging._about", lambda _: b"")


MAP_SWITCHES: Final[dict[MapGuard, Callable[[Org], None]]] = {
    "world": without_world,
    "world-place": without_place,
    "world-asker": without_asker,
    "world-automatic": without_automatic,
    "world-admin": without_admin,
    "world-rules": without_rules,
    "world-personal": without_personal,
    "world-own": without_own,
    "world-consent": without_consent,
    "world-told": without_told,
    "world-fields": without_fields,
    "world-kept": without_kept,
    "world-named": without_named,
    "world-thing": without_thing,
    "world-work": without_work,
    "world-note": without_note,
    "world-origin": without_origin,
    "world-agents": without_agents,
    "world-inside": without_inside,
    "world-query": without_query,
    "world-query-place": without_query_place,
    "world-sent-place": without_sent_place,
    "world-systems": without_systems,
    "world-list": without_list,
    "world-steps": without_steps,
    "world-now": without_now,
    "world-open": without_open,
    "world-mark": without_mark,
    "world-along": without_along,
    "world-card": without_card,
    "world-cursor": without_cursor,
}
