"""A member's personal notes with Oscar (§7a.5): what he keeps about them, and what they
write there themselves.

One is written by `save_note`, whoever writes it, which overwrites and drops nothing unseen:

* one close to a note that is there is not saved until the call says which it takes the
  place of, or that both stay (`SimilarNotes`);
* the notes always present are few and short. One more than that is refused with the list
  (`AlwaysFull`), and so is every other way to have one more (`edit_note`, `check_room`);
* what the person wrote or reworded themselves Oscar replaces only word for word as he
  proposed it in the message they answered (`_agreed`), and never makes it always present or
  takes its end off (`_keep_their_settings`). A replaced note is archived, and can be brought
  back;
* it takes over what the replaced ones hold (`memory.router.write_memory`).

He names and is shown only notes he may use in this turn (`Turn`); any other is unknown.

Nobody waits for a note that somebody else is changing (`NoteBusy`): a run's transaction
stays open for minutes."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, delete, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.copilot.wording import is_among, pieces_of, says_something
from oc8.data_rights.asker import resolve_asker
from oc8.data_rights.pins import less_own_of
from oc8.data_rights.touched import (
    ASKED_BY_RUN,
    closed_entries,
    distinct_entries,
    entries_of,
    holds_only,
)
from oc8.ids import uuid_or_none
from oc8.knowledge.embedding_policy import model_receives_local_content
from oc8.memory.router import (
    LOCAL_ONLY_KEY,
    MAX_MEMORY_CONTENT_LENGTH,
    NOTE_KINDS,
    MemoryWriteError,
    checked_title,
    embed_query,
    embedded_text,
    has_expired,
    marks_of_notes,
    pass_on_areas,
    refuse_secrets,
    title_of,
    unexpired,
    usable_notes,
    write_memory,
)

#: What stands in every turn of the member's stays short.
ALWAYS_NOTES: Final = 20
ALWAYS_CHARACTERS: Final = 2000
#: Cosine similarity from which on a note may say the same as another. Higher than the
#: learning's (`learning.reconcile`): there a model decides, here a person is kept waiting.
SIMILAR_MIN_SCORE: Final = 0.75
#: Up to here a note the person wrote is replaced only once they were shown all of it: some
#: six lines on a phone, so that it and the new one fit one message. A longer one goes by its
#: title.
QUOTED_IN_FULL: Final = 500


#: From here on an end cannot be told in every timezone, and "never" is no end.
FAR_END: Final = dt.datetime(9000, 1, 1, tzinfo=dt.UTC)


class _Unset:
    """An argument that was not given, where None means something."""


UNSET: Final = _Unset()


class UnknownNote(MemoryWriteError):
    """No note of this person's that the caller may name."""

    def __init__(self) -> None:
        super().__init__("there is no note of this person's with that id")


class NoteBusy(MemoryWriteError):
    """The note is being changed at this moment, by a turn of Oscar's or on the page."""

    code = "note_busy"

    def __init__(self) -> None:
        super().__init__("nothing is saved: the note is being changed right now, try again")


class NoteBlocked(MemoryWriteError):
    """The note is one of `hidden_notes`."""

    code = "note_blocked"

    def __init__(self) -> None:
        super().__init__(
            "this note is from a system your administrators have blocked for personal logins. "
            "Until the block ends you can only delete it"
        )


class NewerNoteBlocked(MemoryWriteError):
    """A version of the note that would be put aside for it is one of `hidden_notes`."""

    code = "newer_note_blocked"

    def __init__(self) -> None:
        super().__init__(
            "there is a newer version of this note, from a system your administrators have "
            "blocked for personal logins. You can bring this one back when the block ends"
        )


class NotSaved(MemoryWriteError):
    """Nothing was saved; `notes` are those the caller has to decide about."""

    def __init__(self, message: str, notes: Sequence[m.MemoryRecord]) -> None:
        super().__init__(message)
        self.notes = list(notes)


class SimilarNotes(NotSaved):
    code = "similar_notes"


class AlwaysFull(NotSaved):
    code = "always_full"


@dataclass(frozen=True)
class Turn:
    """The turn of the member's in which Oscar writes: `run` answers them."""

    run: m.AgentRun
    task_id: uuid.UUID
    model_locality: str | None = None
    timezone: dt.tzinfo = dt.UTC


async def member_behind_run_task(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task: m.Task | None,
    run_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """The member whose chat session opened `task`, or None.

    None as well when `run_id` is a chat run whose turn that member did not
    write -- the same rule as `control_tools._resolve_agent_actor`, told by the
    writer's id (`person.wrote_the_turn`), never by a sign-in name: that may be
    the member's own by now. A colleague's words in her chat neither read nor
    write her notes."""
    if task is None:
        return None
    from oc8.agent.control_tools import _member_behind_task, turn_is_members

    member = await _member_behind_task(db, tenant_id=tenant_id, task=task)
    if member is None or not await turn_is_members(
        db, tenant_id=tenant_id, run_id=run_id, member=member
    ):
        return None
    return member.id


async def _copilot_store_id(
    db: AsyncSession, *, tenant_id: uuid.UUID, assistant_id: uuid.UUID
) -> uuid.UUID | None:
    store_id: uuid.UUID | None = await db.scalar(
        select(m.MemoryStore.id).where(
            m.MemoryStore.tenant_id == tenant_id,
            m.MemoryStore.tier == "agent",
            m.MemoryStore.owner_id == assistant_id,
        )
    )
    return store_id


async def list_notes(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    include_rejected: bool = False,
) -> list[m.MemoryRecord]:
    """The member's own Copilot notes, newest first -- proposals (`pending`,
    lessons waiting for the member) among them; rejected proposals, kept for
    the audit, only with `include_rejected`."""
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant_id)
    if store_id is None:
        return []
    stmt = (
        select(m.MemoryRecord)
        .where(
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
        .order_by(m.MemoryRecord.created_at.desc())
    )
    if not include_rejected:
        stmt = stmt.where(m.MemoryRecord.status != "rejected")
    rows = await db.execute(stmt)
    return list(rows.scalars())


async def only_when_needed(
    db: AsyncSession, notes: Collection[m.MemoryRecord], *, member_id: uuid.UUID
) -> set[uuid.UUID]:
    """Those of the member's notes that Oscar's turns do not start with, always present or
    not, as they would mark a turn that holds nothing yet (`memory.router.own_notes`)."""
    in_use = [
        note
        for note in notes
        if note.status == "approved" and note.archived_at is None and not has_expired(note)
    ]
    marks = await marks_of_notes(db, in_use)
    return {note_id for note_id, held in marks.items() if less_own_of(member_id, held)}


async def hidden_notes(
    db: AsyncSession, tenant_id: uuid.UUID, notes: Collection[m.MemoryRecord]
) -> frozenset[uuid.UUID]:
    """Those that hold what was read on a person's own login from a system an administrator
    has blocked since: until the block ends their text is shown to nobody, not even to that
    person (`data_rights.touched.closed_entries`)."""
    holds = {note.id: entries_of(note.record_metadata) for note in notes}
    closed = await closed_entries(db, tenant_id, frozenset().union(*holds.values()))
    return frozenset(note_id for note_id, entries in holds.items() if entries & closed)


async def refuse_hidden(
    db: AsyncSession, tenant_id: uuid.UUID, notes: Collection[m.MemoryRecord]
) -> None:
    if await hidden_notes(db, tenant_id, notes):
        raise NoteBlocked


async def _not_hidden(
    db: AsyncSession, tenant_id: uuid.UUID, *among: ColumnElement[bool]
) -> ColumnElement[bool]:
    """The condition on the queried notes, those `among` admits, for none of `hidden_notes`:
    what is told to nobody is not hinted at either."""
    stored = m.MemoryRecord.record_metadata.expression
    entries = await distinct_entries(db, stored, *among)
    closed = await closed_entries(db, tenant_id, entries)
    return holds_only(stored, entries - closed) if closed else true()


async def member_note(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    note_id: uuid.UUID,
) -> m.MemoryRecord | None:
    """The member's own Copilot note `note_id` (rejected ones too), or None --
    another member's note is a miss. What the member may do with it (edit,
    restore, accept or reject a proposed lesson) is `learning.proposals`."""
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant_id)
    if store_id is None:
        return None
    note: m.MemoryRecord | None = await db.scalar(
        select(m.MemoryRecord).where(
            m.MemoryRecord.id == note_id,
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
    )
    return note


async def delete_note(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    note_id: uuid.UUID,
) -> bool:
    note = await member_note(
        db,
        tenant_id=tenant_id,
        member_id=member_id,
        assistant_id=assistant_id,
        note_id=note_id,
    )
    if note is None:
        return False
    await _hold(db, [note.id])
    await db.delete(note)
    await db.flush()
    return True


async def _hold(db: AsyncSession, ids: Collection[uuid.UUID]) -> None:
    """Lock the notes until the end of the transaction, or `NoteBusy` at once."""
    note = m.MemoryRecord.id
    free = select(note).where(note.in_(list(ids))).order_by(note)
    held = set(await db.scalars(free.with_for_update(skip_locked=True)))
    if held != set(ids):
        raise NoteBusy


async def delete_member_notes(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    from oc8.agent.assistant import _load_assistant

    # Never create one: a tenant without a Copilot has no notes to remove.
    assistant = await _load_assistant(db, tenant_id=tenant_id)
    if assistant is None:
        return
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant.id)
    if store_id is None:
        return
    await db.execute(
        delete(m.MemoryRecord).where(
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
    )


def written_by_member(note: m.MemoryRecord) -> bool:
    """Whether the words are the person's: written, reworded or agreed to by them."""
    from oc8.learning.reconcile import person_edited

    return note.origin == "manual" or person_edited(note)


def _of(member_id: uuid.UUID) -> ColumnElement[bool]:
    """The queried note is the member's own and in use. Only Oscar's notes name one."""
    note = m.MemoryRecord
    return and_(
        note.record_metadata["member_id"].astext == str(member_id),
        note.status == "approved",
        note.archived_at.is_(None),
    )


async def similar_notes(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
    embedding: list[float] | None,
    limit: int = 3,
    allowed: ColumnElement[bool] | None = None,
    include_local_only: bool = False,
) -> list[m.MemoryRecord]:
    """The member's own notes that may say the same, the closest first; none without an
    embedding. `allowed`: a condition on those to choose from, so that one it leaves out
    takes no place of another."""
    if embedding is None:
        return []
    note = m.MemoryRecord
    distance = note.embedding.cosine_distance(embedding)
    stmt = select(note).where(
        _of(member_id),
        unexpired(),
        distance <= 1.0 - SIMILAR_MIN_SCORE,
        true() if allowed is None else allowed,
    )
    if not include_local_only:
        stmt = stmt.where(note.record_metadata[LOCAL_ONLY_KEY].astext.is_distinct_from("true"))
    return list(await db.scalars(stmt.order_by(distance, note.id).limit(limit)))


async def check_room(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
    member_id: uuid.UUID,
    content: str,
    title: str | None,
    without: Collection[uuid.UUID] = (),
    shown: ColumnElement[bool] | None = None,
) -> None:
    """Refuse (`AlwaysFull`) one more note that is always present, beside those there are
    but `without`. `shown`: which of them the caller may be told of. One of `hidden_notes`
    takes no room, as it is in no turn and nobody could shorten it; when the block ends there
    may be too many, of which none is dropped.

    Not locked: a run's transaction is open for minutes, and whoever waited for it could
    not save. Two at the same moment may make it one too many, of which none is dropped."""
    note = m.MemoryRecord
    theirs = and_(note.store_id == store_id, _of(member_id))
    there = and_(
        theirs,
        unexpired(),
        note.kind == "always",
        note.id.not_in(list(without)),
        await _not_hidden(db, tenant_id, theirs),
    )
    held = list(await db.scalars(select(note).where(there).order_by(note.created_at, note.id)))
    used = sum(len(kept.content) + len(kept.title or "") for kept in held)
    needed = len(content) + len(title or "")
    if len(held) < ALWAYS_NOTES and used + needed <= ALWAYS_CHARACTERS:
        return
    if shown is not None:
        may_show = set(await db.scalars(select(note.id).where(there, shown)))
        held = [kept for kept in held if kept.id in may_show]
    raise AlwaysFull(
        f"nothing is saved: at most {ALWAYS_NOTES} notes of {ALWAYS_CHARACTERS} characters "
        f"together are always present ({used} characters are used, this one needs {needed}). "
        "Merge some, or have one looked up instead",
        held,
    )


async def _named(
    db: AsyncSession,
    ids: Collection[uuid.UUID],
    *,
    store_id: uuid.UUID,
    member_id: uuid.UUID,
    allowed: ColumnElement[bool],
) -> list[m.MemoryRecord]:
    """The notes with these ids as they are now, all of them or `UnknownNote`."""
    if not ids:
        return []
    note = m.MemoryRecord
    stmt = (
        select(note)
        .where(note.id.in_(list(ids)), note.store_id == store_id, _of(member_id), allowed)
        .order_by(note.id)
        .execution_options(populate_existing=True)
    )
    found = {named.id: named for named in await db.scalars(stmt)}
    if set(ids) - set(found):
        raise UnknownNote
    return [found[note_id] for note_id in dict.fromkeys(ids)]


async def _answered(db: AsyncSession, run: m.AgentRun, member_id: uuid.UUID) -> list[str]:
    """What the member had before them when they wrote what `run` goes by: Oscar's message
    right before theirs, and the questions of this run they answered."""
    from oc8.chat.tree import path_before

    context = run.context or {}
    session_id = uuid_or_none(context.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id is not None else None
    if session is None:
        return []
    message = m.ChatMessage
    shown: list[str] = []
    answering = uuid_or_none(context.get("reply_to_message_id"))
    theirs = await db.get(message, answering) if answering is not None else None
    if (
        theirs is not None
        and theirs.session_id == session.id
        and theirs.author_member_id == member_id
    ):
        for before in reversed(await path_before(db, session=session, message=theirs)):
            if before.role == "user":
                break
            shown.append(before.content)
    answers = await db.scalars(
        select(message.parts).where(
            message.session_id == session.id,
            message.role == "user",
            message.author_member_id == member_id,
            message.parts.contains([{"type": "answers", ASKED_BY_RUN: str(run.id)}]),
        )
    )
    for parts in answers:
        for part in parts or []:
            shown.extend(
                str(question.get("prompt"))
                for question in part.get("questions") or []
                if part.get(ASKED_BY_RUN) == str(run.id)
                # One may be left out.
                and (part.get("answers") or {}).get(question.get("id"))
            )
    return shown


async def _agreed(
    db: AsyncSession,
    turn: Turn,
    member_id: uuid.UUID,
    wording: Sequence[Sequence[str]],
    instead: str = "",
) -> None:
    """Refuse to replace what the person wrote unless all of `wording` stood in one message
    they answered, each in one of its forms and as a piece of its own (`copilot.wording`).
    Whether the answer was a yes Oscar reads; what it was about he does not get to say.
    `instead`: what else he can do than ask."""
    if not all(any(says_something(form) for form in forms) for forms in wording):
        raise MemoryWriteError(
            "nothing is saved: a note or a title of nothing but marks cannot be shown to the "
            "person who wrote what it replaces. They can change that themselves, under Notes"
        )
    for text in await _answered(db, turn.run, member_id):
        pieces = pieces_of(text)
        if all(any(is_among(form, pieces) for form in forms) for forms in wording):
            return
    raise MemoryWriteError(
        "nothing is saved: the person wrote or reworded that note themselves. Propose the "
        "change in your answer and ask whether it is right. Show each of these word for word "
        "and whole, as a block quote of its own (> , an empty line after it) or in double "
        "quotation marks, without a link or html: "
        + "; ".join(json.dumps(forms[0], ensure_ascii=False) for forms in wording)
        + ". When they agree, call this again with the same arguments"
        + instead
    )


def _as_shown(note: m.MemoryRecord) -> list[str]:
    """How the person can be shown what is replaced: all of it, or by its title if it is
    long (`QUOTED_IN_FULL`); they find that among the archived ones."""
    if len(note.content) <= QUOTED_IN_FULL:
        return [note.content]
    title = title_of(note)
    return [title, title.rstrip("…"), note.content]


def _keep_their_settings(
    theirs: Sequence[m.MemoryRecord], *, kind: str, expires_at: dt.datetime | None
) -> None:
    """Refuse what only the person decides about a note of theirs, whether Oscar said so or
    it came from another note replaced along with it."""
    fewer = "replace fewer notes at once"
    kinds = {note.kind for note in theirs}
    if kinds != {kind}:
        way = f"set kind='{next(iter(kinds))}', or {fewer}" if len(kinds) == 1 else fewer
        raise MemoryWriteError(
            f"nothing is saved: this would be kind '{kind}', and whether a note the person "
            f"wrote is always present they decide themselves, under Notes. Instead {way}"
        )
    if expires_at is None and any(note.expires_at is not None for note in theirs):
        raise MemoryWriteError(
            "nothing is saved: this would have no end, and the end of a note the person wrote "
            "they take off themselves, under Notes. Instead name its last day in expires_at, "
            f"or {fewer}"
        )


def _checked_end(expires_at: dt.datetime | None) -> dt.datetime | None:
    if expires_at is not None and expires_at <= dt.datetime.now(dt.UTC):
        raise MemoryWriteError("a note cannot end in the past", code="past_end")
    _refuse_far_end(expires_at)
    return expires_at


def _refuse_far_end(expires_at: dt.datetime | None) -> None:
    if expires_at is not None and expires_at >= FAR_END:
        raise MemoryWriteError("that day is too far away", code="far_end")


def _end_of(replaced: Sequence[m.MemoryRecord]) -> dt.datetime | None:
    """Until when what takes their place holds: none if one of them has no end."""
    ends = [note.expires_at for note in replaced if not has_expired(note)]
    known = [end for end in ends if end is not None]
    return max(known) if known and len(known) == len(ends) else None


async def save_note(
    db: AsyncSession,
    *,
    agent: m.Agent,
    member_id: uuid.UUID,
    content: str,
    kind: str | None = None,
    title: str | None = None,
    expires_at: dt.datetime | _Unset | None = UNSET,
    replaces: Collection[uuid.UUID] = (),
    keep_both: bool = False,
    turn: Turn | None = None,
) -> m.MemoryRecord:
    """Save a note for the member: written by Oscar in `turn`, or without one by themselves.

    What Oscar does not say of kind, title and end is as with the one note it replaces; of
    several, always present if one was, and until the last of their ends. The person sees in
    the form what they save."""
    run = turn.run if turn is not None else None
    if not content.strip():
        raise MemoryWriteError("content must not be empty")
    if len(content) > MAX_MEMORY_CONTENT_LENGTH:
        raise MemoryWriteError(f"content exceeds {MAX_MEMORY_CONTENT_LENGTH} characters")
    if kind not in (None, *NOTE_KINDS):
        raise MemoryWriteError(f"kind is one of {', '.join(NOTE_KINDS)}")
    if not isinstance(expires_at, _Unset):
        expires_at = _checked_end(expires_at)
    title = checked_title(title, content)
    refuse_secrets(content, title)

    store_id = await _copilot_store_id(db, tenant_id=agent.tenant_id, assistant_id=agent.id)
    allowed: ColumnElement[bool] = true()
    locality = turn.model_locality if turn is not None else None
    asker = await resolve_asker(db, run) if run is not None else None
    if store_id is not None and run is not None and asker is not None:
        allowed = and_(
            unexpired(), await usable_notes(db, store_id, agent=agent, asker=asker, run=run)
        )
        if not await model_receives_local_content(db, agent, locality):
            local_only = m.MemoryRecord.record_metadata[LOCAL_ONLY_KEY].astext
            allowed = and_(allowed, local_only.is_distinct_from("true"))

    async def show(refusal: NotSaved) -> NotSaved:
        # Oscar is told what they say, so his run holds what they hold.
        if asker is not None:
            await pass_on_areas(db, run, refusal.notes, asker=asker)
        return refusal

    replaced: list[m.MemoryRecord] = []
    if replaces:
        if store_id is None:
            raise UnknownNote
        replaced = await _named(
            db, replaces, store_id=store_id, member_id=member_id, allowed=allowed
        )
        if turn is None:
            # Of those `allowed` says so for Oscar: to him there is no such note.
            await refuse_hidden(db, agent.tenant_id, replaced)
        if asker is not None:
            # Before any refusal: some say what stands in them.
            await pass_on_areas(db, run, replaced, asker=asker)
    of_old = replaced if turn is not None else []
    if any((note.record_metadata or {}).get(LOCAL_ONLY_KEY) for note in replaced):
        locality = "local"
    if kind is None:
        kind = "always" if any(note.kind == "always" for note in of_old) else "lookup"
    if title is None and len(of_old) == 1:
        title = checked_title(of_old[0].title, content)
        refuse_secrets(content, title)
    end_is_derived = isinstance(expires_at, _Unset)
    if isinstance(expires_at, _Unset):
        expires_at = _end_of(of_old)
        _refuse_far_end(expires_at)

    # Judged by what it comes to, not by what was said: the rest is derived.
    theirs = [note for note in replaced if written_by_member(note)]
    if turn is not None and replaced:
        _keep_safeguards(replaced)
    if turn is not None and theirs:
        _keep_their_settings(theirs, kind=kind, expires_at=expires_at)

    if store_id is not None and not replaced and not keep_both:
        if turn is None:
            theirs_here = and_(m.MemoryRecord.store_id == store_id, _of(member_id))
            allowed = await _not_hidden(db, agent.tenant_id, theirs_here)
        embedding = await embed_query(
            db,
            agent=agent,
            tenant_id=agent.tenant_id,
            text=embedded_text(content, title),
            model_locality=locality,
            run=run,
        )
        note = m.MemoryRecord
        # Word for word the same is found without an embedder too.
        same = select(note).where(
            _of(member_id), unexpired(), allowed, func.lower(note.content) == content.lower()
        )
        close = await similar_notes(
            db,
            member_id=member_id,
            embedding=embedding,
            allowed=allowed,
            # `allowed` says so for Oscar; the person sees all of theirs.
            include_local_only=True,
        ) or list(await db.scalars(same.limit(1)))
        if close:
            raise await show(SimilarNotes("nothing is saved yet: there are similar notes", close))
    if kind == "always":
        try:
            if store_id is not None:
                await check_room(
                    db,
                    tenant_id=agent.tenant_id,
                    store_id=store_id,
                    member_id=member_id,
                    content=content,
                    title=title,
                    without=[note.id for note in replaced],
                    shown=allowed,
                )
            elif len(content) + len(title or "") > ALWAYS_CHARACTERS:
                raise AlwaysFull(
                    f"nothing is saved: a note always present has at most {ALWAYS_CHARACTERS} "
                    "characters",
                    [],
                )
        except AlwaysFull as full:
            raise await show(full) from None

    if turn is not None and theirs:
        instead = ""
        wording = [[content], *map(_as_shown, theirs)]
        # Carried over from the one it replaces it is the person's own.
        if title is not None and not (len(replaced) == 1 and title == replaced[0].title):
            wording.append([title])
        if expires_at is not None and any(note.expires_at != expires_at for note in theirs):
            wording.append([last_day(expires_at, turn.timezone)])
            if end_is_derived:
                instead = (
                    ". The end comes from another of the notes: to keep the person's, name its "
                    "last day in expires_at, or replace fewer notes at once"
                )
        await _agreed(db, turn, member_id, wording, instead)

    if replaced and store_id is not None:
        before = [_state(note) for note in replaced]
        await _hold(db, [note.id for note in replaced])
        replaced = await _named(
            db, replaces, store_id=store_id, member_id=member_id, allowed=allowed
        )
        if [_state(note) for note in replaced] != before:
            raise MemoryWriteError(
                "nothing is saved: the note was changed meanwhile, try again", code="note_changed"
            )

    metadata: dict[str, Any] = {} if turn is None else {"task_id": str(turn.task_id)}
    if len(replaced) == 1:
        metadata["previous_record_id"] = str(replaced[0].id)
    saved = await write_memory(
        db,
        tenant_id=agent.tenant_id,
        agent=agent,
        tier="agent",
        content=content,
        metadata=metadata,
        member_id=member_id,
        model_locality=locality,
        # Wording the person agreed to is theirs like what they wrote.
        origin="manual" if turn is None or theirs else "agent",
        source_run_id=run.id if run is not None else None,
        replaces=replaced,
        kind=kind,
        title=title,
        expires_at=expires_at,
    )
    now = dt.datetime.now(dt.UTC)
    for old in replaced:
        old.archived_at = now
    if replaced:
        saved.use_count = max(note.use_count or 0 for note in replaced)
        saved.last_used_at = now
    await db.flush()
    return saved


def _state(note: m.MemoryRecord) -> tuple[object, ...]:
    """What was decided by when the note was looked at."""
    return note.content, note.title, note.kind, note.expires_at, note.origin


def last_day(expires_at: dt.datetime, timezone: dt.tzinfo) -> str:
    """The last day a note holds on, as `parse_end` takes it."""
    last = expires_at - dt.timedelta(microseconds=1)
    try:
        return last.astimezone(timezone).date().isoformat()
    except OverflowError:  # One stored before `FAR_END` was.
        return last.date().isoformat()


def end_of(last: dt.date, timezone: dt.tzinfo) -> dt.datetime:
    """When a note ends that holds on this day still."""
    try:
        after = last + dt.timedelta(days=1)
        return dt.datetime.combine(after, dt.time(), timezone).astimezone(dt.UTC)
    except OverflowError:
        raise MemoryWriteError("that day is too far away", code="far_end") from None


def parse_end(raw: object, timezone: dt.tzinfo) -> dt.datetime | None:
    """`expires_at` as Oscar names it: a day, to its end where the organisation is, or a
    moment; "never" for none."""
    text = str(raw).strip()
    if text.lower() == "never":
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return end_of(dt.date.fromisoformat(text), timezone)
        moment = dt.datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone)
        return moment.astimezone(dt.UTC)
    except (ValueError, OverflowError):
        raise MemoryWriteError(
            'expires_at is a day like 2026-12-31, a moment in ISO 8601, or "never"'
        ) from None


def _keep_safeguards(replaced: Sequence[m.MemoryRecord]) -> None:
    """What a person's no taught him he does not write over, as no later lesson does
    (`learning.reconcile.supersede_lesson`)."""
    from oc8.learning.reconcile import is_protected

    for note in replaced:
        if note.origin == "learned" and not written_by_member(note) and is_protected(note.content):
            raise MemoryWriteError(
                "nothing is saved: that note is a safeguard learned from the person's "
                "feedback. They can change it themselves, under Notes"
            )


async def edit_note(
    db: AsyncSession,
    *,
    agent: m.Agent,
    note: m.MemoryRecord,
    member_id: uuid.UUID,
    content: str | None = None,
    kind: str | None = None,
    title: str | _Unset | None = UNSET,
    expires_at: dt.datetime | _Unset | None = UNSET,
) -> m.MemoryRecord:
    """The member changes a note of theirs; what is not given stays."""
    from oc8.learning.proposals import ProposalConflict, edit_record
    from oc8.learning.reconcile import EDITED_BY_KEY

    was_archived = note.archived_at is not None
    await _hold(db, [note.id])
    await db.refresh(note)
    if note.archived_at is not None and not was_archived:
        raise ProposalConflict("the note was replaced meanwhile")
    if note.status == "rejected":
        raise ProposalConflict("a rejected record is kept for the audit and not edited")
    new_content = note.content if content is None else content
    new_title = checked_title(note.title if isinstance(title, _Unset) else title, new_content)
    refuse_secrets(new_content, new_title)
    new_kind = note.kind if kind is None else kind
    end = note.expires_at if isinstance(expires_at, _Unset) else _checked_end(expires_at)

    was_present = note.kind == "always" and not has_expired(note)
    longer = len(new_content) + len(new_title or "") > len(note.content) + len(note.title or "")
    is_present = new_kind == "always" and (end is None or end > dt.datetime.now(dt.UTC))
    if is_present and note.archived_at is None and (longer or not was_present):
        await check_room(
            db,
            tenant_id=note.tenant_id,
            store_id=note.store_id,
            member_id=member_id,
            content=new_content,
            title=new_title,
            without=[note.id],
        )
    if new_content != note.content or new_title != note.title:
        await edit_record(
            db,
            agent=agent,
            record=note,
            content=new_content,
            title=new_title,
            member_id=member_id,
        )
    if note.origin == "learned" and (new_kind, end) != (note.kind, note.expires_at):
        # A later lesson takes the place of one no person touched, and has neither.
        note.record_metadata = {**note.record_metadata, EDITED_BY_KEY: str(member_id)}
    note.kind = new_kind
    note.expires_at = end
    await db.flush()
    return note


async def restore_note(
    db: AsyncSession, *, note: m.MemoryRecord, member_id: uuid.UUID
) -> m.MemoryRecord:
    """Bring back an archived note of the member's (`learning.proposals.restore_record`)."""
    from oc8.learning.proposals import chain_of, restore_record

    # The other versions of it go, but none unread.
    versions = await chain_of(db, note)
    chain = [version.id for version in versions]
    await _hold(db, chain)
    await db.refresh(note)
    live = [version for version in versions if version.archived_at is None]
    if await hidden_notes(db, note.tenant_id, live):
        raise NewerNoteBlocked
    _refuse_far_end(note.expires_at)
    if note.archived_at is not None and note.kind == "always" and not has_expired(note):
        await check_room(
            db,
            tenant_id=note.tenant_id,
            store_id=note.store_id,
            member_id=member_id,
            content=note.content,
            title=note.title,
            without=chain,
        )
    await restore_record(db, note)
    return note


async def accept_note(
    db: AsyncSession, *, note: m.MemoryRecord, member_id: uuid.UUID
) -> m.MemoryRecord:
    """The member accepts a lesson he proposed (`learning.proposals.accept_proposal`)."""
    from oc8.learning.proposals import accept_proposal

    await _hold(db, [note.id])
    await db.refresh(note)
    if note.kind == "always" and not has_expired(note):
        await check_room(
            db,
            tenant_id=note.tenant_id,
            store_id=note.store_id,
            member_id=member_id,
            content=note.content,
            title=note.title,
        )
    return await accept_proposal(db, note, member_id=member_id)


async def reject_note(db: AsyncSession, *, note: m.MemoryRecord) -> m.MemoryRecord:
    """The member rejects a lesson he proposed (`learning.proposals.reject_proposal`)."""
    from oc8.learning.proposals import reject_proposal

    await _hold(db, [note.id])
    await db.refresh(note)
    return await reject_proposal(db, note)
