"""What keeps a member's own appointments, mails and chats to them and their Oscar, one
protection at a time, and how each is taken away."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import true, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import bind_member

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `owner`: the query asks for the member who reads. `rls`: so does the database.
#: `only-oscar`: of all runs only those of Oscar in a conversation of theirs ask at all.
#: `followup`: none of those that go on by the clock.
#: `mark`: a run notes that it was told of them. `asked`: what such a run asks, it asks
#: them alone. `apart`: nothing of an entry gets into the
#: shared map. `words`: the audit leaves out what was looked for. `backup`: nor does a
#: backup have them. `backup-work`: nor what others made of them. `gone`: what a
#: login read goes with it, and with its owner. `session`: whose they are is said by who is
#: signed in. `states`: what is missing is said of the asker's own accounts. `notice`: that
#: one is paused is told to its member. `direct`: a group is no chat with one person.
OwnGuard = Literal[
    "own-owner",
    "own-rls",
    "own-only-oscar",
    "own-followup",
    "own-mark",
    "own-asked",
    "own-apart",
    "own-words",
    "own-backup",
    "own-backup-work",
    "own-gone",
    "own-session",
    "own-states",
    "own-notice",
    "own-direct",
]


def without_owner(world: Org) -> None:
    """The query asks for everybody's."""
    world.monkeypatch.setattr("oc8.world.own.read._theirs", lambda *_: (true(), true()))


def without_rls(world: Org) -> None:
    """The database shows every row of the organisation (`map_personal.stored`)."""
    world.rows_are_open = True


def without_only_oscar(world: Org) -> None:
    """Whatever run asks is answered as Anna is."""
    from oc8.world import asking

    look = asking.world_sight

    async def hers(*_: Any, **__: Any) -> uuid.UUID:
        return world.people["anna"]

    async def as_anna(*args: Any, **kw: Any) -> Any:
        sight = await look(*args, **kw)
        return dataclasses.replace(sight, member_id=world.people["anna"], themselves=True)

    world.monkeypatch.setattr("oc8.world.own.whose.whose_own", hers)
    world.monkeypatch.setattr(asking, "world_sight", as_anna)


def without_followup(world: Org) -> None:
    """A follow-up is a turn like any other."""
    world.monkeypatch.setattr("oc8.world.own.whose._is_follow_up", lambda _run: False)


def without_mark(world: Org) -> None:
    """A run does not note that it was told of somebody's own."""
    from oc8.world import asking

    mark = asking.mark_run

    async def of_the_map_alone(
        db: AsyncSession, run: m.AgentRun, asker: Any, made_from: Any
    ) -> None:
        kept = {entry for entry in made_from if not entry.startswith("oc8/personal")}
        await mark(db, run, asker, frozenset(kept))

    world.monkeypatch.setattr(asking, "mark_run", of_the_map_alone)


def without_asked(world: Org) -> None:
    """What a run asks is for whoever answers for its department."""

    async def nobody(*_: Any, **__: Any) -> dict[uuid.UUID, uuid.UUID | None]:
        return {}

    for module in ("oc8.data_rights.results", "oc8.workspace.queue", "oc8.api.v1.run"):
        world.monkeypatch.setattr(f"{module}.for_one_alone", nobody)


def without_apart(world: Org) -> None:
    """An entry is a record of the map as well (`map_personal.stored`)."""
    world.own_is_shared = True


def without_words(world: Org) -> None:
    """The audit tells what a tool was asked."""
    world.monkeypatch.setattr("oc8.audit.tool_calls.OWN_TOOL_NAMES", frozenset())


def without_backup(world: Org) -> None:
    """A backup has every table, and is made by whoever sees every row."""
    from oc8.backup import tables

    without_rls(world)
    kept = {name for name in tables.EXCLUDED_TABLES if not name.startswith("world_own")}
    world.monkeypatch.setattr(tables, "EXCLUDED_TABLES", frozenset(kept))


def without_backup_work(world: Org) -> None:
    """Only what Oscar himself did stays out of a backup."""
    from sqlalchemy import false

    world.monkeypatch.setattr("oc8.backup.oscar.holds_own_sql", lambda _entries: false())


def without_gone(world: Org) -> None:
    """What a login read outlives it, and so does what a member had who left."""

    async def kept(db: AsyncSession, login: m.Credential) -> None:
        other = m.Credential(
            tenant_id=login.tenant_id,
            name="another",
            credential_type=login.credential_type,
            field_values={},
            secret_refs={},
            owner_member_id=login.owner_member_id,
        )
        db.add(other)
        await db.flush()
        assert login.owner_member_id is not None
        await bind_member(db, login.owner_member_id)
        source = m.WorldOwnSource
        of = update(source).where(source.credential_id == login.id)
        await db.execute(of.values(credential_id=other.id))
        await bind_member(db, None)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.own.gone.forget_login", kept)
    world.monkeypatch.setattr("oc8.world.own.gone.forget_member", nothing)


def without_session(world: Org) -> None:
    """Whoever is signed in is taken for Anna."""
    from oc8.data_rights.asker import Asker

    async def anna(*_: Any, **__: Any) -> Asker:
        return Asker("person", world.people["anna"])

    for module in ("oc8.api.v1.world_own", "oc8.api.v1.world"):
        world.monkeypatch.setattr(f"{module}.subject_asker", anna)


def without_states(world: Org) -> None:
    """Of whom something is missing nobody looks."""
    from oc8.world.own import sources

    for name in ("not_all_here", "chats_read_at"):
        real = getattr(sources, name)

        def of_anna(real: Any) -> Any:
            async def asked(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: Any) -> Any:
                return await real(db, tenant_id=tenant_id, member_id=world.people["anna"])

            return asked

        world.monkeypatch.setattr(sources, name, of_anna(real))


def without_notice(world: Org) -> None:
    """That an account is paused goes to everybody."""
    from oc8.notifications import events

    real = events.notify

    async def all_of_them(*args: Any, **kw: Any) -> None:
        await real(*args, **{**kw, "member_ids": list(world.people.values())})

    world.monkeypatch.setattr(events, "notify", all_of_them)


def without_direct(world: Org) -> None:
    """A messenger takes a group for a chat with whoever writes (`chats._in_a_group`)."""
    world.groups_are_direct = True


OWN_SWITCHES: Final[dict[OwnGuard, Callable[[Org], None]]] = {
    "own-owner": without_owner,
    "own-rls": without_rls,
    "own-only-oscar": without_only_oscar,
    "own-followup": without_followup,
    "own-mark": without_mark,
    "own-asked": without_asked,
    "own-apart": without_apart,
    "own-words": without_words,
    "own-backup": without_backup,
    "own-backup-work": without_backup_work,
    "own-gone": without_gone,
    "own-session": without_session,
    "own-states": without_states,
    "own-notice": without_notice,
    "own-direct": without_direct,
}
