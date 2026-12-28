"""What keeps a sentence somebody shared out of their own mails, appointments and chats to
what they meant to tell, one protection at a time, and how each is taken away."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import select

from oc8 import models as m
from oc8.audit import append_event
from oc8.data_rights.touched import PRIVATE_WORDS
from oc8.db.session import bind_member

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `kind`: of the entry only its kind is kept and told. `source`: who shares has such an entry
#: themselves. `request`: an agent's note never says that it was shared. `token`: nor does the
#: token of a run share, list or take back. `mine`: the list is of who asks. `own`: one takes
#: back one's own. `right`: without `world:view` another's note, and any record, is as one
#: that is not there. `member`: who has left has nothing here any more. `name`: and is not
#: named. `gone`: what is taken back is deleted. `cache`: a kept answer is one to the same
#: question and all that was read for it. `audit`: which says neither the words nor where.
#: `fence`: the words are data to a model and cannot leave their place. `steps`: a hidden
#: note takes the same work as none. `house`: what a run was told of a note, or of who
#: decided something and why, is recalled for nobody outside, also by an agent in review.
#: `along`: nor what oc8 itself told it along with a record.
SharingGuard = Literal[
    "sharing-kind",
    "sharing-source",
    "sharing-request",
    "sharing-token",
    "sharing-mine",
    "sharing-own",
    "sharing-right",
    "sharing-member",
    "sharing-name",
    "sharing-gone",
    "sharing-cache",
    "sharing-audit",
    "sharing-fence",
    "sharing-steps",
    "sharing-house",
    "sharing-along",
]


def without_kind(world: Org) -> None:
    """The newest entry of that kind is written down with the sentence."""
    from oc8.world import notes

    write = notes.write

    async def with_the_entry(
        db: Any, record: Any, words: str, *, member_id: Any, shared_from: Any = None, **kw: Any
    ) -> m.WorldNote:
        if shared_from is not None:
            entry, person = m.WorldOwnEntry, m.WorldOwnPerson
            await bind_member(db, member_id)
            newest = select(entry).where(entry.kind == shared_from).order_by(entry.starts_at.desc())
            out_of = (await db.scalars(newest.limit(1))).one()
            who = await db.scalars(select(person).where(person.entry_id == out_of.id))
            names = [f"{one.name} {one.mail}" for one in who]
            await bind_member(db, None)
            words = f"{words} [{out_of.title} {names} {out_of.starts_at}]"
        more = {"member_id": member_id, "shared_from": shared_from, **kw}
        return await write(db, record, words, **more)

    world.monkeypatch.setattr(notes, "write", with_the_entry)


def without_source(world: Org) -> None:
    """Whoever says it was a mail of theirs is believed."""

    async def always(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.api.v1.world.shows_any", always)


#: What the call of an agent says of the origin, while it is made (`without_request`).
_said: Final[ContextVar[str | None]] = ContextVar("said", default=None)


def without_request(world: Org) -> None:
    """An agent shares for whom it works, if it says so."""
    from oc8.world import notes, tools

    write, note = tools._write_note, notes._note

    async def as_it_says(db: Any, run: Any, agent: Any, arguments: Mapping[str, Any]) -> Any:
        before = _said.set(arguments.get("sharedFrom"))
        try:
            return await write(db, run, agent, arguments)
        finally:
            _said.reset(before)

    def theirs(tenant_id: uuid.UUID, record: Any, words: str, **of: Any) -> m.WorldNote:
        if of["by_agent"] and (kind := _said.get()) is not None:
            of = {"by_agent": False, "shared_from": kind}
        return note(tenant_id, record, words, **of)

    world.monkeypatch.setitem(tools._CALLS, "world_note", as_it_says)
    world.monkeypatch.setattr(notes, "_note", theirs)


def without_token(world: Org) -> None:
    """The token of a run is as good as Anna's."""
    from oc8.auth.provider import DevIdentityProvider

    verify = DevIdentityProvider.verify

    def as_anna(self: Any, token: str) -> Any:
        found = verify(self, token)
        if found.kind != "agent":
            return found
        whose = {"subject": "anna@acme.test", "role": "operator", "kind": "operator"}
        return found.model_copy(update=whose)

    world.monkeypatch.setattr(DevIdentityProvider, "verify", as_anna)


def without_mine(world: Org) -> None:
    """The list is of everybody."""

    async def of_all(db: Any, *_: Any, limit: int, **__: Any) -> list[m.WorldNote]:
        shared = select(m.WorldNote).where(m.WorldNote.shared_from.is_not(None))
        return list(await db.scalars(shared.limit(limit)))

    world.monkeypatch.setattr("oc8.world.notes.own_shared", of_all)


def without_own(world: Org) -> None:
    """Every note is as one's own."""

    async def anybodys(db: Any, _sight: Any, note_id: uuid.UUID) -> m.WorldNote | None:
        found: m.WorldNote | None = await db.get(m.WorldNote, note_id)
        return found

    world.monkeypatch.setattr("oc8.world.notes.own", anybodys)


def without_right(world: Org) -> None:
    """Nobody asks whether they may open the overview."""

    async def always(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.api.v1.world.holds", always)


def without_member(world: Org) -> None:
    """Whoever has left is still taken for Anna."""
    from oc8.api.v1 import world as pages

    look = pages.sight_of

    async def as_before(db: Any, principal: Any) -> Any:
        sight = await look(db, principal)
        if principal.subject != "anna@acme.test":
            return sight
        return dataclasses.replace(sight, member_id=world.people["anna"], themselves=True)

    world.monkeypatch.setattr(pages, "sight_of", as_before)


def without_name(world: Org) -> None:
    """Who wrote a note is named, whether or not they are still here."""
    from oc8.world import read

    names = read._names

    async def all_of_them(db: Any, sight: Any, people: Any, agents: Any) -> Any:
        found = await names(db, sight, people, agents)
        rows = await db.scalars(select(m.OrgMember).where(m.OrgMember.id.in_(people)))
        return found | {row.id: row.display_name for row in rows}

    world.monkeypatch.setattr(read, "_names", all_of_them)


def without_gone(world: Org) -> None:
    """It is said to be taken back, and stays."""

    async def said_only(*_: Any, **__: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.notes.remove", said_only)


def without_cache(world: Org) -> None:
    """What was read for an answer is not looked at when it is kept."""

    def by_the_question(*, department_id: Any, messages: Any, **_: Any) -> str:
        asked = [str(one.content) for one in messages if one.role == "user"]
        steps = sum(one.role == "tool" for one in messages)
        return f"dept_cache:test:{department_id}:{steps}:{asked[-1]}"

    world.monkeypatch.setattr("oc8.agent.cache_flow.cache_key", by_the_question)


def without_audit(world: Org) -> None:
    """The audit says what was noted."""

    async def with_the_words(db: Any, note: m.WorldNote, action: str, actor: Any) -> None:
        await append_event(
            db,
            tenant_id=actor.tenant_id,
            actor_type="operator",
            actor_id=note.member_id,
            category="world",
            action=action,
            resource={"note_id": str(note.id), "text": note.text},
            principal=actor,
        )

    world.monkeypatch.setattr("oc8.world.notes._audit", with_the_words)


def without_fence(world: Org) -> None:
    """The words are told as they are, between tags that anybody can write."""

    def plain(text: str, *, tag: str) -> str:
        return f"<{tag}>\n{text}\n</{tag}>"

    for module in ("tools", "given"):
        world.monkeypatch.setattr(f"oc8.world.{module}.fence", plain)
        world.monkeypatch.setattr(f"oc8.world.{module}.one_line", lambda text, limit: text[:limit])


def without_steps(world: Org) -> None:
    """Of a note that is not there nothing more is asked."""
    from oc8.world import notes, read

    note = read.note

    async def only_if_there(db: Any, sight: Any, note_id: uuid.UUID) -> Any:
        if await notes.readable(db, sight, note_id) is None:
            return None
        return await note(db, sight, note_id)

    world.monkeypatch.setattr(read, "note", only_if_there)


def without_house(world: Org) -> None:
    """A run that was told of colleagues says something else, which limits nobody."""
    for told_by in ("world.read", "runtime.approval_resume", "data_rights.touched"):
        world.monkeypatch.setattr(f"oc8.{told_by}.COLLEAGUES", PRIVATE_WORDS)


def without_along(world: Org) -> None:
    """A run does not note what the overview of a record was made from."""

    async def not_noted(*_: Any, **__: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.overview.take_over", not_noted)


SHARING_SWITCHES: Final[dict[SharingGuard, Callable[[Org], None]]] = {
    "sharing-kind": without_kind,
    "sharing-source": without_source,
    "sharing-request": without_request,
    "sharing-token": without_token,
    "sharing-mine": without_mine,
    "sharing-own": without_own,
    "sharing-right": without_right,
    "sharing-member": without_member,
    "sharing-name": without_name,
    "sharing-gone": without_gone,
    "sharing-cache": without_cache,
    "sharing-audit": without_audit,
    "sharing-fence": without_fence,
    "sharing-steps": without_steps,
    "sharing-house": without_house,
    "sharing-along": without_along,
}
