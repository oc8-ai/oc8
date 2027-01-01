"""`own_chats`: a person's own old conversations with Oscar, found and read by him while they
talk to him (`world.own.whose`). It is asked, fenced and noted in the audit as the tools of
the map are (`world.tools`).

Theirs is what the chat list shows them, less the chat of this turn: no temporary one, none
of a colleague, none with another agent. Of such a chat only the branch on screen counts, and
of that what the person may see now, as on the page (`chat.told`), and what the model of this
run may get (`chat.replay.withheld`). The rest is left out without a word: neither a number,
nor a date, nor that there is more tells of it.

What the runs behind the words had read is taken over into this run before a word is told,
else a chat would wash it clean. Follow-up turns and notices are left out: Oscar or oc8 wrote
them, and no run on them says what they were made from.

Looked for by ILIKE over the messages of one member. A full-text index would never be used:
row-level security keeps `@@`, which is not leakproof, from every index."""

from __future__ import annotations

import datetime as dt
import math
import re
import time
import unicodedata
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, exists, func, not_, or_, select, true
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from oc8 import models as m
from oc8.chat.replay import withheld
from oc8.chat.told import restricted_among, told_to
from oc8.chat.tree import visible_ids
from oc8.config import get_settings
from oc8.copilot.privacy import oscar_agent_ids
from oc8.data_rights.touched import runs_behind, runs_mark, take_over
from oc8.db.lists import one_of
from oc8.db.savepoints import contained
from oc8.ids import uuid_or_none
from oc8.runtime.fencing import one_line
from oc8.runtime.run_context import merge_context
from oc8.triggers.zones import zone_for_member
from oc8.world.asking import Asked
from oc8.world.calls import Refused, Told, time_of, words_of
from oc8.world.own import whose
from oc8.world.telling import as_json, clean, filled

#: The most hits, and the most chats of a list.
MOST_HITS: Final = 20
#: How long all of the looking may take. It is a run's own transaction that waits.
MOST_S: Final[float] = 4
#: Of what is searched for the first that differ: each is a condition of its own.
_MOST_WORDS: Final = 8
_MOST_TEXT: Final = 200
#: The most characters of a hit, of a message that is read, and of a title.
_HIT_CHARS: Final = 240
_MESSAGE_CHARS: Final = 3000
_TITLE_CHARS: Final = 80
#: The most characters of an answer, and what its entries may take of that.
_ROOM: Final = 7800
_ROOM_OF_ENTRIES: Final = 6200
#: About what a chat takes in an answer (`_named`), with its time.
_CHAT_SIZE: Final = 270
#: How many messages are looked at in one go: twice as many each time, up to the most.
_AT_ONCE: Final = 50
_MOST_AT_ONCE: Final = 1000
#: For a chat without a title, or with one that may not be told.
_NO_TITLE: Final = "Chat"
#: What Postgres calls a statement that ran into its limit.
_CANCELLED: Final = "57014"


class TooBroad(Exception):
    """It took longer than `MOST_S`. That says nothing of what is there."""


@dataclass(frozen=True)
class Title:
    text: str
    #: The message it was made from, unless the person named the chat.
    made_from: m.ChatMessage | None = None
    may_be_told: bool = True


@dataclass(frozen=True)
class Asking:
    """Whose chats are read, for which model, and in which turn."""

    member_id: uuid.UUID
    tenant_id: uuid.UUID
    model_locality: str
    this_chat: uuid.UUID | None
    until: float = field(default_factory=lambda: time.monotonic() + MOST_S)
    #: By chat, the messages on its visible branch, and its title.
    _visible: dict[uuid.UUID, frozenset[uuid.UUID]] = field(default_factory=dict)
    _titles: dict[uuid.UUID, Title] = field(default_factory=dict)

    def chats(self) -> tuple[ColumnElement[bool], ...]:
        """Which chats there are for them."""
        chat = m.ChatSession
        return (
            chat.tenant_id == self.tenant_id,
            chat.member_id == self.member_id,
            chat.kind == "chat",
            chat.temporary.is_(False),
            chat.agent_id.in_(oscar_agent_ids()),
            *([chat.id != self.this_chat] if self.this_chat is not None else []),
        )

    async def shows(self, db: AsyncSession, chat_id: uuid.UUID, message_id: uuid.UUID) -> bool:
        if chat_id not in self._visible:
            self.in_time()
            chat = await db.get_one(m.ChatSession, chat_id)
            self._visible[chat_id] = frozenset(await visible_ids(db, session=chat))
        return message_id in self._visible[chat_id]

    async def title(self, db: AsyncSession, chat_id: uuid.UUID) -> Title:
        if chat_id not in self._titles:
            self.in_time()
            self._titles[chat_id] = await _title(db, self, chat_id)
        return self._titles[chat_id]

    def in_time(self) -> None:
        if time.monotonic() > self.until:
            raise TooBroad


@dataclass(frozen=True)
class Said:
    message: m.ChatMessage
    text: str
    #: Of a message somebody else wrote: their name.
    by: str | None

    @property
    def at(self) -> dt.datetime:
        return self.message.created_at


@dataclass(frozen=True)
class Found:
    """Newest first."""

    said: list[Said]
    more: bool


@dataclass(frozen=True)
class _Candidate:
    """A message before anybody looked who may see it."""

    id: uuid.UUID
    chat_id: uuid.UUID
    at: dt.datetime
    #: All that is looked for is in it, and any of it. The rest is in the title.
    has_all: bool
    has_any: bool


type Size = Callable[[Said], int]


async def has_chats(db: AsyncSession, asking: Asking) -> bool:
    return bool(await db.scalar(select(exists().where(*asking.chats()))))


async def search(
    db: AsyncSession,
    asking: Asking,
    words: Sequence[str],
    *when: ColumnElement[bool],
    before: dt.datetime | None = None,
    size: Size,
) -> Found:
    """The messages in which, or in the title of whose chat, each of `words` is, also as a
    part of a longer one. Of a chat whose title alone has them, the last message `when`;
    if that is not `before`, an earlier page had it."""
    message, chat = m.ChatMessage, m.ChatSession
    said = [_has(message.content, word) for word in words]
    # The main conversation has the same name for everybody.
    titled = [and_(not_(chat.main), _has(chat.title, word)) for word in words]
    either = [or_(*both) for both in zip(said, titled, strict=True)]
    found = await _candidates(db, asking, *either, *when, has=(and_(*said), or_(*said)))
    return await _page(_shown(db, asking, found, before=before), size)


def _has(column: InstrumentedAttribute[str], word: str) -> ColumnElement[bool]:
    return or_(*(column.icontains(form, autoescape=True) for form in _forms(word)))


def _forms(word: str) -> list[str]:
    """As it is, and with what is above or below a letter as part of it or on its own: a
    system stores what was typed or pasted in one way or the other."""
    return list(dict.fromkeys([word, *(unicodedata.normalize(f, word) for f in ("NFC", "NFD"))]))


async def list_period(
    db: AsyncSession, asking: Asking, *when: ColumnElement[bool], size: Size
) -> Found:
    """Of each chat in which something was said then the last of it."""
    message = m.ChatMessage
    last = func.max(message.created_at)
    chats = await db.execute(
        _messages(select(message.session_id, last), asking, *when)
        .group_by(message.session_id)
        .order_by(last.desc(), message.session_id.desc())
    )
    found: list[Said] = []
    for chat_id, at in chats.tuples().all():
        # `at` may be of a hidden one: what is shown of a chat is never later.
        if len(found) > MOST_HITS and _newest_first(found)[MOST_HITS].at >= at:
            break
        there = await _candidates(db, asking, message.session_id == chat_id, *when)
        async for one in _shown(db, asking, there):
            found.append(one)
            break
    return await _page(_each(_newest_first(found)), size)


async def read(
    db: AsyncSession, asking: Asking, chat: m.ChatSession, *when: ColumnElement[bool], size: Size
) -> Found:
    there = await _candidates(db, asking, m.ChatMessage.session_id == chat.id, *when)
    return await _page(_shown(db, asking, there), size, most=len(there))


# --------------------------------------------------------------- what of it is shown


def _messages(query: Any, asking: Asking, *where: ColumnElement[bool]) -> Any:
    return query.join(m.ChatSession, m.ChatSession.id == m.ChatMessage.session_id).where(
        *asking.chats(),
        m.ChatMessage.tenant_id == asking.tenant_id,
        m.ChatMessage.role.in_(("user", "assistant")),
        m.ChatMessage.content != "",
        *where,
    )


async def _candidates(
    db: AsyncSession,
    asking: Asking,
    *where: ColumnElement[bool],
    has: tuple[ColumnElement[bool], ColumnElement[bool]] = (true(), true()),
) -> list[_Candidate]:
    message = m.ChatMessage
    rows = await db.execute(
        _messages(
            select(message.id, message.session_id, message.created_at, *has), asking, *where
        ).order_by(message.created_at.desc(), message.id.desc())
    )
    return [_Candidate(*row) for row in rows.tuples()]


async def _shown(
    db: AsyncSession,
    asking: Asking,
    candidates: Sequence[_Candidate],
    *,
    before: dt.datetime | None = None,
) -> AsyncIterator[Said]:
    """Those of them `before` that the person is shown and the model may get, in the same
    order. It goes on until it is asked for no more, there are none or the time is over."""
    begin, many = 0, _AT_ONCE
    #: Chats that were found by their title alone.
    by_title: set[uuid.UUID] = set()
    while begin < len(candidates):
        asking.in_time()
        some = {}
        for one in candidates[begin : begin + many]:
            told_before = before is not None and one.at >= before
            if told_before if one.has_any else one.chat_id in by_title:
                continue
            if not await asking.shows(db, one.chat_id, one.id):
                continue
            # Else what is searched for would tell a title that is not shown.
            if one.has_all or (await asking.title(db, one.chat_id)).may_be_told:
                some[one.id] = one
        begin, many = begin + many, min(many * 2, _MOST_AT_ONCE)
        found = await db.scalars(select(m.ChatMessage).where(one_of(m.ChatMessage.id, some)))
        by_id = {row.id: row for row in found}
        rows = [by_id[one] for one in some if one in by_id]
        told = await told_to(db, rows, writer=asking.member_id, owner=asking.member_id)
        for row in rows:
            if row.id in told.hidden or withheld(
                row, model_locality=asking.model_locality, told=told
            ):
                continue
            text = told.answer(row) if row.role == "assistant" else row.content
            if not text.strip():
                continue
            if not some[row.id].has_any:
                if row.session_id in by_title:
                    continue
                by_title.add(row.session_id)
                if before is not None and row.created_at >= before:
                    continue
            yield Said(row, text, told.by_others.get(row.id))


async def _title(db: AsyncSession, asking: Asking, chat_id: uuid.UUID) -> Title:
    """oc8 names a chat after the first message of a person in it (`chat.service._title_seed`),
    so its title is told where that one may be, on whichever branch it is."""
    message = m.ChatMessage
    chat = await db.get_one(m.ChatSession, chat_id)
    text = clean(chat.title, _TITLE_CHARS) or _NO_TITLE
    if chat.title_source == "user" or chat.main:
        return Title(text)
    first = await db.scalar(
        select(message)
        .where(
            message.tenant_id == asking.tenant_id,
            message.session_id == chat_id,
            message.role == "user",
            func.btrim(message.content) != "",
        )
        .order_by(message.id)
        .limit(1)
    )
    if first is None:
        return Title(text)
    told = await told_to(db, [first], writer=asking.member_id, owner=asking.member_id)
    if first.id in told.hidden or withheld(first, model_locality=asking.model_locality, told=told):
        return Title(_NO_TITLE, may_be_told=False)
    return Title(text, first)


async def _each(some: Iterable[Said]) -> AsyncIterator[Said]:
    for one in some:
        yield one


def _newest_first(some: Iterable[Said]) -> list[Said]:
    return sorted(some, key=lambda one: (one.at, one.message.id), reverse=True)


async def _page(shown: AsyncIterator[Said], size: Size, *, most: int = MOST_HITS) -> Found:
    """As many as have room, and whether there is another. Those of one moment stay together:
    the next page begins before the last of this one."""
    kept: list[Said] = []
    left = _ROOM_OF_ENTRIES
    async for one in shown:
        left -= size(one)
        if kept and kept[-1].at != one.at and (len(kept) >= most or left < 0):
            return Found(kept, more=True)
        kept.append(one)
    return Found(kept, more=False)


# --------------------------------------------------------------------- the call itself


async def answer(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    """What `own_chats` says, before it is put into words for the model (`world.tools`)."""
    from oc8.data_rights.asker import resolve_asker  # it reaches modules that import the map

    member_id = await whose.whose_own(db, run, agent, await resolve_asker(db, run))
    if member_id is None:
        return Asked(None, frozenset())
    action = words_of(arguments.get("action"))
    if action not in ("search", "list", "read"):
        raise Refused("`action` has to be search, list or read")
    part = _part(arguments.get("part")) if action == "read" and arguments.get("message") else 1
    words = _words(arguments.get("text"))
    if action == "search" and not words:
        raise Refused("`text` has to say what is looked for")
    zone = await zone_for_member(db, tenant_id=run.tenant_id, member_id=member_id)
    when = []
    if (since := time_of(arguments.get("since"), "since", zone)) is not None:
        when.append(m.ChatMessage.created_at >= since)
    if (until := time_of(arguments.get("until"), "until", zone, ends=True)) is not None:
        when.append(m.ChatMessage.created_at < until)

    before = time_of(arguments.get("before"), "before", zone)

    def size_of_hit(one: Said) -> int:
        return len(as_json(_hit(one, words, zone))) + _CHAT_SIZE // 3

    def size_of_message(one: Said) -> int:
        return len(as_json(_message(one, zone, part))) + 2

    try:
        async with _limited(db):
            asking = await asking_for(db, run, agent, member_id)
            chat = None
            if action == "read" or arguments.get("chat"):
                chat = await _chat(db, asking, arguments.get("chat"))
            if action == "search":
                if chat is not None:
                    when.append(m.ChatMessage.session_id == chat.id)
                found = await search(db, asking, words, *when, before=before, size=size_of_hit)
            elif action == "read" and chat is not None:
                if arguments.get("message"):
                    when.append(m.ChatMessage.id == uuid_or_none(arguments["message"]))
                if before is not None:
                    when.append(m.ChatMessage.created_at < before)
                found = await read(db, asking, chat, *when, size=size_of_message)
            else:
                found = await list_period(db, asking, *when, size=lambda _: _CHAT_SIZE)
            chats = dict.fromkeys(one.message.session_id for one in found.said)
            titles = {chat_id: await asking.title(db, chat_id) for chat_id in chats}
    except TooBroad:
        raise Refused(
            "looking through the conversations took too long, which says nothing of what is "
            "there. Please narrow the period with `since` and `until`"
        ) from None
    await _mark(db, run, found, titles)
    if found.said and part > (parts := _parts(found.said[0].text)):
        raise Refused(f"`part` has to be from 1 to {parts} for this message")
    return Asked(await _told(action, found, titles, words, zone, part), frozenset())


def _part(raw: Any) -> int:
    said = words_of(raw) or "1"
    if not (said.isdecimal() and len(said) < 7 and int(said) > 0):
        raise Refused("`part` has to be a number from 1")
    return int(said)


def _words(raw: Any) -> list[str]:
    """As they are written: the lower case of some letters is not found where they are."""
    text = one_line(str(raw)[:_MOST_TEXT], _MOST_TEXT) if raw is not None else ""
    once = {unicodedata.normalize("NFC", word).casefold(): word for word in text.split()}
    return list(once.values())[:_MOST_WORDS]


@asynccontextmanager
async def _limited(db: AsyncSession) -> AsyncIterator[None]:
    """No statement in it takes longer than `MOST_S`; how long they take together says
    `Asking.in_time`. What fails leaves the caller's transaction, and its limit, as they were."""
    try:
        async with contained(db):
            before = await db.scalar(select(func.current_setting("statement_timeout")))
            limit = f"{math.ceil(MOST_S * 1000)}ms"
            await db.execute(select(func.set_config("statement_timeout", limit, True)))
            yield
            await db.execute(select(func.set_config("statement_timeout", before or "0", True)))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _CANCELLED:
            raise
        raise TooBroad from None


async def asking_for(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, member_id: uuid.UUID
) -> Asking:
    # Deferred: both reach modules that import the tools.
    from oc8.agent.control_tools import pinned_model_locality
    from oc8.agents.versioning import resolve_version

    pinned = await resolve_version(db, run, agent)
    return Asking(
        member_id=member_id,
        tenant_id=run.tenant_id,
        model_locality=await pinned_model_locality(db, agent, pinned),
        this_chat=uuid_or_none((run.context or {}).get("chat_session_id")),
    )


async def _chat(db: AsyncSession, asking: Asking, raw: Any) -> m.ChatSession:
    chat_id = uuid_or_none(raw)
    # None is the id of no chat.
    query = select(m.ChatSession).where(*asking.chats(), m.ChatSession.id == chat_id)
    chat: m.ChatSession | None = await db.scalar(query)
    if chat is None:
        # The same for a colleague's, for this one and for one that never was.
        raise Refused("there is no such conversation of theirs")
    return chat


async def _mark(
    db: AsyncSession, run: m.AgentRun, found: Found, titles: Mapping[uuid.UUID, Title]
) -> None:
    """Before anything is told: `run` holds from now on what these words were made from."""
    told = [one.message for one in found.said]
    told += [title.made_from for title in titles.values() if title.made_from is not None]
    if not told:
        return
    behind = await runs_behind(db, one_of(m.ChatMessage.id, {message.id for message in told}))
    mark = await runs_mark(db, behind.values())
    await take_over(db, run, mark.entries, readers=mark.readers)
    if await restricted_among(db, told):
        await merge_context(db, run, {"contains_restricted": True})


# ------------------------------------------------------------- how the model is told


async def _told(
    action: str,
    found: Found,
    titles: Mapping[uuid.UUID, Title],
    words: Sequence[str],
    zone: dt.tzinfo,
    part: int,
) -> Told:
    today = dt.datetime.now(zone)
    notes = [f"Today is {today:%A, %Y-%m-%d} where the person is ({zone}), and so are the times."]
    if found.said:
        notes.append("Newest first.")
    head: dict[str, Any] = {}
    parts: dict[str, Sequence[Mapping[str, Any]]] = {}
    chats = [_named(chat_id, title) for chat_id, title in titles.items()]
    rest = "Ask for a shorter time with `since` and `until`."
    if action == "list":
        # One of each, in the order of the titles.
        times = [{"at": _time(one, zone)} for one in found.said]
        parts["chats"] = [chat | at for chat, at in zip(chats, times, strict=True)]
    elif found.said:
        rest = f"Go on with `before` {_time(found.said[-1], zone)} and all else as it is."
        if action == "search":
            parts = {"hits": [_hit(one, words, zone) for one in found.said], "chats": chats}
        else:
            [head] = chats
            parts["messages"] = [_message(one, zone, part) for one in found.said]
        if any("message" in one for one in (*parts.get("hits", ()), *parts.get("messages", ()))):
            notes.append(
                "An entry with a `message` is only a piece of it: `read` its `chat` with that "
                "`message`, and `part` 2 and so on, for all of it."
            )
    return Told(
        frozenset(),
        head=head,
        parts=parts,
        more=found.more,
        rest=lambda _: rest,
        notes=notes,
        room=_ROOM,
    )


def _time(one: Said, zone: dt.tzinfo) -> str:
    """Whole, as the next page begins there."""
    return one.at.astimezone(zone).isoformat()


def _named(chat_id: uuid.UUID, title: Title) -> dict[str, Any]:
    base = get_settings().frontend_base_url.rstrip("/")
    link = f"{base}/oscar?session={chat_id}"
    return {"chat": str(chat_id), "title": title.text, "link": link}


def _who(one: Said) -> dict[str, Any]:
    if one.message.role == "assistant":
        return {"who": "you"}
    if one.by is not None:
        return {"who": "a colleague", "name": clean(one.by, _TITLE_CHARS)}
    return {"who": "the person"}


def _flat(text: str) -> str:
    return one_line(text, len(text) + 1)


def _parts(text: str) -> int:
    return max(1, math.ceil(len(_flat(text)) / _MESSAGE_CHARS))


def _message(one: Said, zone: dt.tzinfo, part: int) -> dict[str, Any]:
    """A long one in parts, of which this is the `part`th, from 1."""
    said = {"at": _time(one, zone), **_who(one)}
    if (parts := _parts(one.text)) == 1:
        return {**said, "text": _flat(one.text)}
    text = _flat(one.text)[(part - 1) * _MESSAGE_CHARS : part * _MESSAGE_CHARS]
    text = f"{'…' if part > 1 else ''}{text}{'…' if part < parts else ''}"
    return {**said, "message": str(one.message.id), "part": part, "parts": parts, "text": text}


def _hit(one: Said, words: Sequence[str], zone: dt.tzinfo) -> dict[str, Any]:
    return filled(
        chat=str(one.message.session_id),
        message=str(one.message.id) if len(_flat(one.text)) > _HIT_CHARS else "",
        at=_time(one, zone),
        **_who(one),
        text=_around(one.text, words),
    )


def _around(text: str, words: Sequence[str]) -> str:
    """The piece of `text` in which the first of `words` stands."""
    flat = _flat(text)
    if len(flat) <= _HIT_CHARS:
        return flat
    forms = (form for word in words for form in _forms(word))
    places = (re.search(re.escape(form), flat, re.IGNORECASE) for form in forms)
    at = min((place.start() for place in places if place is not None), default=0)
    begin = max(0, min(at - _HIT_CHARS // 3, len(flat) - _HIT_CHARS))
    piece = flat[begin : begin + _HIT_CHARS].strip()
    return f"{'…' if begin else ''}{piece}{'…' if begin + _HIT_CHARS < len(flat) else ''}"


__all__ = [
    "Asking",
    "TooBroad",
    "answer",
    "asking_for",
    "has_chats",
    "list_period",
    "read",
    "search",
]
