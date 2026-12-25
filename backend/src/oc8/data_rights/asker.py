"""Who is asking: whose data rights a run works under.

Two answers would leak. Naming a person who did not ask lends their rights to
somebody else; calling a run a person caused `automatic` lifts the limit, as
automatic runs are not restricted. So every doubt is `unidentified`, which has
no rights.

Not `connections.acting.resolve_acting_person`: that one says whose ACCOUNT a
run may use, and a schedule may use its creator's -- its creator did not ask.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.context import BATCH_SOURCE
from oc8.collab.flow_context import (
    FLOW_ASKER_KEY,
    FLOW_SOURCE,
    FLOW_WITHHELD_KEY,
    TRIGGER_ID_KEY,
)
from oc8.connections.acting import ACTING_PERSON_WITHHELD, _active
from oc8.connections.causal import causal_ancestors, causal_root, has_causal_link
from oc8.db.lists import one_of
from oc8.db.once import each_query_once
from oc8.ids import uuid_or_none
from oc8.runtime.busy import is_conversation_key
from oc8.runtime.person import (
    NOBODYS_THEN_WORDS,
    PERSON_KEYS,
    SOMEONE_ELSES_WORDS,
    STILL_THEIRS_TO_SEE,
    WORDS_IN_AN_EARLIER_STAGE,
    WORDS_SINCE,
    is_withheld,
    person_context,
    present,
    words_ended_its_persons_part,
    wrote_the_turn,
)
from oc8.runtime.run_context import append_text_author

#: The context key a run carries its asker under when nothing else on it can
#: tell. Written by core only (`asker_stamp`); `intake.enqueue_run` drops it
#: from every run whose source is not in `STAMPED_SOURCES`.
ASKER_KEY: Final = "asker"
#: An `event` or `webhook` run always carries it, `automatic` included
#: (`triggers.scheduler.fire_trigger`): one without is `unidentified`.
STAMPED_SOURCES: Final = frozenset(
    {"handoff", "decision", "event", "webhook", FLOW_SOURCE, BATCH_SOURCE}
)
#: The context key naming who wrote free text into a run after it started: a
#: list of member ids, null for one nobody can name. Written by core only
#: (`record_text_author`, `with_text_author`); `intake.enqueue_run` drops it
#: from every run.
TEXT_AUTHORS_KEY: Final = "__text_authors"
#: Runs another run or a handoff started. What they carry (`trigger_id`,
#: `on_behalf_of`) is a copy, which says whose account applies, not who asked.
_CONTINUED_SOURCES: Final = frozenset({"delegation", "decision", "handoff"})


@dataclass(frozen=True)
class Asker:
    kind: Literal["person", "unidentified", "automatic"]
    member_id: uuid.UUID | None
    #: The root of the work is a conversation with somebody outside the
    #: organisation. Only with `unidentified`; false for every other doubt.
    outside: bool = False

    @property
    def unasked(self) -> bool:
        """Nobody of the organisation asked: what is read is judged by nobody's
        rights in it."""
        return self.kind == "automatic" or self.outside


UNIDENTIFIED: Final = Asker("unidentified", None)
AUTOMATIC: Final = Asker("automatic", None)
OUTSIDE: Final = Asker("unidentified", None, outside=True)


def webhook_asker(trigger: m.Trigger) -> Asker:
    """Who is behind a call of a webhook trigger's URL."""
    return OUTSIDE if trigger.carries_messages else AUTOMATIC


def asker_stamp(asker: Asker) -> dict[str, Any]:
    """The context keys that hand `asker` on to a run with no causal link."""
    member_id = str(asker.member_id) if asker.member_id is not None else None
    return {ASKER_KEY: {"kind": asker.kind, "member_id": member_id, "outside": asker.outside}}


def from_nobody_known(context: Mapping[str, Any]) -> bool:
    """Whether the run `context` is for was caused by somebody nobody can name,
    a person outside among them. Two such stamps are equal and still two people."""
    stamp = context.get(ASKER_KEY)
    return isinstance(stamp, Mapping) and stamp.get("kind") == UNIDENTIFIED.kind


async def resolve_asker(db: AsyncSession, run: m.AgentRun) -> Asker:
    """The person `run` answers to, `automatic`, or `unidentified`.

    Work nobody asked for answers to whoever wrote into it, or into a run it
    comes from, since: one member, else nobody. A person's run stays theirs
    until somebody else answers it, or a run it comes from, in their own words,
    or decides a held call of it with some (`end_persons_part`); then it answers
    to nobody. An outside one stays outside, whoever writes."""
    asker = await _cause(db, run)
    if asker.kind == "unidentified":
        return asker
    contexts = [_context(run)]
    async for ancestor in causal_ancestors(db, run):
        contexts.append(_context(ancestor))
    if asker.kind == "person":
        return UNIDENTIFIED if any(map(words_ended_its_persons_part, contexts)) else asker
    return await _written_by(db, run.tenant_id, [c.get(TEXT_AUTHORS_KEY) for c in contexts])


async def end_persons_part(
    db: AsyncSession, run: m.AgentRun, author: uuid.UUID | None
) -> dict[str, Any]:
    """The context keys that end what `run` may do as its person, now that
    `author` (None: nobody can name them) wrote their own words into it: no
    personal account and no data rights from here on, for whatever it starts
    too (R61, R62). Empty when it could be for nobody else than `author`, now
    or later (`_possible_persons`). Automatic work answers to them
    (`resolve_asker`); only the account it may borrow is withheld."""
    persons = await _possible_persons(db, run)
    if not persons or (author is not None and persons == {author}):
        return {}
    before = _context(run).get(ACTING_PERSON_WITHHELD)
    if before == SOMEONE_ELSES_WORDS:
        return {}  # it never was their request
    theirs = not present(before) or before in STILL_THEIRS_TO_SEE
    return {ACTING_PERSON_WITHHELD: WORDS_SINCE if theirs else NOBODYS_THEN_WORDS}


async def words_end_account(db: AsyncSession, run: m.AgentRun, author: uuid.UUID | None) -> bool:
    """Whether `author`'s own words would take a person's account away from
    `run` (`end_persons_part`): for the line that says so before they write.
    Only one it may use now, not one somebody could still lend it: their words
    end that chance too, but nothing the reader could notice."""
    from oc8.connections.access import lent_account  # it reaches back here

    if await lent_account(db, run) is None:
        return False
    return bool(await end_persons_part(db, run, author))


async def runs_that_lose_their_account(
    db: AsyncSession, runs: Collection[m.AgentRun], author: uuid.UUID | None
) -> set[uuid.UUID]:
    """`words_end_account` for a page of runs."""
    with each_query_once(db):
        await load_chats_and_triggers(db, runs)
        return {run.id for run in runs if await words_end_account(db, run, author)}


async def load_chats_and_triggers(db: AsyncSession, runs: Iterable[m.AgentRun]) -> None:
    """Read together what tells whose work the runs are: within
    `each_query_once` each run then finds its own in the session."""
    contexts = [_context(run) for run in runs]
    for model, key in ((m.ChatSession, "chat_session_id"), (m.Trigger, TRIGGER_ID_KEY)):
        if ids := {uuid_or_none(ctx.get(key)) for ctx in contexts} - {None}:
            await db.execute(select(model).where(one_of(model.id, ids)))


async def _possible_persons(db: AsyncSession, run: m.AgentRun) -> set[uuid.UUID | None]:
    """Whoever `run` asks for or may come to act through, whether or not it
    does right now: a trigger's creator can agree, or somebody take it over,
    while the run waits. None: somebody nobody can tell yet. In the order of
    `connections.acting.resolve_acting_person`."""
    persons: set[uuid.UUID | None] = set()
    asked = await _cause(db, run)
    if asked.member_id is not None:
        persons.add(asked.member_id)
    ctx = _context(run)
    if is_withheld(ctx):
        return persons
    if present(ctx.get("on_behalf_of")):
        persons.add(uuid_or_none(ctx["on_behalf_of"]))
    elif present(ctx.get("chat_session_id")):
        session_id = uuid_or_none(ctx["chat_session_id"])
        session = await db.get(m.ChatSession, session_id) if session_id is not None else None
        if session is not None and session.tenant_id == run.tenant_id:
            persons.add(session.member_id)
    elif present(ctx.get("trigger_id")):
        trigger_id = uuid_or_none(ctx["trigger_id"])
        trigger = await db.get(m.Trigger, trigger_id) if trigger_id is not None else None
        if trigger is not None and trigger.tenant_id == run.tenant_id:
            persons.add(trigger.created_by_member_id)
    return persons


async def _written_by(db: AsyncSession, tenant_id: uuid.UUID, marks: Iterable[object]) -> Asker:
    authors: set[str | None] = set()
    for mark in marks:
        if mark is None:
            continue
        if not isinstance(mark, list):
            return UNIDENTIFIED
        authors.update(a if isinstance(a, str) else None for a in mark)
    if not authors:
        return AUTOMATIC
    return await member_asker(db, tenant_id, authors.pop()) if len(authors) == 1 else UNIDENTIFIED


async def record_text_author(
    db: AsyncSession, run: m.AgentRun, member_id: uuid.UUID | None
) -> None:
    """Note on `run` that `member_id` (None: somebody nobody can name) wrote
    free text into it. One statement: the run may be executing."""
    await append_text_author(db, run, _author(member_id))


def with_text_author(context: Mapping[str, Any], member_id: uuid.UUID | None) -> dict[str, Any]:
    """`record_text_author` for a caller about to write the whole context."""
    known = context.get(TEXT_AUTHORS_KEY)
    authors = list(known) if isinstance(known, list) else []
    author = _author(member_id)
    return {**context, TEXT_AUTHORS_KEY: authors if author in authors else [*authors, author]}


def _author(member_id: uuid.UUID | None) -> str | None:
    return str(member_id) if member_id is not None else None


async def asker_after_words(
    db: AsyncSession,
    asker: Asker,
    *,
    tenant_id: uuid.UUID,
    words: str | None,
    author: uuid.UUID | None,
) -> Asker:
    """Whose data rights NEW runs have that carry on `asker`'s work with
    `words` a decider wrote (blank: nobody wrote anything). Their words never
    run without a limit nor under that person's rights: on automatic work they
    run under the decider's own, on a person's under nobody's."""
    if not (words or "").strip():
        return asker
    if asker.kind == "automatic":
        return await member_asker(db, tenant_id, author)
    if asker.kind == "person" and author != asker.member_id:
        return UNIDENTIFIED
    return asker


async def _cause(db: AsyncSession, run: m.AgentRun) -> Asker:
    """Who `run` answers to by how it started.

    A run started from another one is answered by the run at the root of its
    chain, before anything it carries itself: a sub-run of a stranger's
    conversation carries only the trigger, and a schedule's sub-run carries
    the schedule's creator."""
    ctx = _context(run)
    if is_conversation_key(run.coalesce_key):
        return OUTSIDE
    if present(ctx.get("chat_session_id")):
        return await _chat_asker(db, run, ctx)
    if ASKER_KEY in ctx:
        return await _stamped(db, run.tenant_id, ctx[ASKER_KEY])
    if has_causal_link(run):
        root = await causal_root(db, run)
        # A root has no link of its own, so this goes one level down at most.
        return await _cause(db, root) if root is not None else UNIDENTIFIED
    if run.source in _CONTINUED_SOURCES:
        return UNIDENTIFIED
    if present(ctx.get("trigger_id")):
        # A schedule has no other cause. Any other run with a trigger says
        # what caused it in its stamp; without one it is from before the
        # stamp existed, or a path forgot it: doubt.
        return AUTOMATIC if run.source == "cron" else UNIDENTIFIED
    if present(ctx.get("originating_operator")):
        # Deferred: the rehearsal module loads the agent package.
        from oc8.agent.rehearsal import withholds_personal_accounts

        if await withholds_personal_accounts(db, run):
            return UNIDENTIFIED  # a colleague wrote the case the starter runs
        # Told by the id core stored, and only while the name still fits it: a
        # removed starter's name may be somebody else's by now.
        named = await subject_asker(db, run.tenant_id, str(ctx["originating_operator"]))
        stored = await member_asker(db, run.tenant_id, ctx.get("on_behalf_of"))
        return stored if stored == named else UNIDENTIFIED
    return await member_asker(db, run.tenant_id, ctx.get("on_behalf_of"))


async def flow_run_asker(db: AsyncSession, run: m.FlowRun) -> Asker:
    """Who is behind a flow run: the cause of the event that fired its trigger
    (its creator, `started_by`, did not ask), else the member who started it.
    Either way narrowed by what people wrote into it since (`narrow_flow`)."""
    ctx = run.context if isinstance(run.context, dict) else {}
    if run.started_by_trigger_id is not None or TRIGGER_ID_KEY in ctx:
        return await _stamped(db, run.tenant_id, ctx.get(FLOW_ASKER_KEY))
    starter = await member_asker(db, run.tenant_id, run.started_by)
    if FLOW_ASKER_KEY not in ctx:
        return starter
    stamped = await _stamped(db, run.tenant_id, ctx[FLOW_ASKER_KEY])
    return starter if stamped == starter else UNIDENTIFIED


async def flow_person_keys(db: AsyncSession, run: m.FlowRun) -> dict[str, Any]:
    """The context keys that hand on to a run of flow `run` whose data rights it
    has, and that it uses nobody's account once somebody else's own words went
    into an earlier stage (`narrow_flow`)."""
    withheld = (run.context or {}).get(FLOW_WITHHELD_KEY)
    return {
        **asker_stamp(await flow_run_asker(db, run)),
        **({ACTING_PERSON_WITHHELD: WORDS_IN_AN_EARLIER_STAGE} if withheld else {}),
    }


async def narrow_flow(db: AsyncSession, run: m.FlowRun, work: Iterable[m.AgentRun]) -> None:
    """Let the rest of `run` answer to whoever the runs in `work`, which fed it,
    came to answer to: a person wrote into an automatic flow's stage, and what
    the stage made of it goes on to the later ones. It uses no personal account
    either once one of them may not (`end_persons_part`). Never widens. The
    caller holds the run's lock."""
    before = asker = await flow_run_asker(db, run)
    patch: dict[str, Any] = {}
    for fed_by in work:
        if words_ended_its_persons_part(_context(fed_by)):
            patch[FLOW_WITHHELD_KEY] = True
        other = await resolve_asker(db, fed_by)
        if asker.kind == "automatic":
            asker = other
        elif asker.kind == "person" and other not in (asker, AUTOMATIC):
            # `automatic`: work that started before the flow was narrowed.
            asker = UNIDENTIFIED
    if asker != before:
        patch[FLOW_ASKER_KEY] = asker_stamp(asker)[ASKER_KEY]
    if patch:
        run.context = {**(run.context or {}), **patch}
        # The caller's next read of the row (`populate_existing`) would drop it.
        await db.flush()


def _context(run: m.AgentRun) -> Mapping[str, Any]:
    return person_context(run)


async def _chat_asker(db: AsyncSession, run: m.AgentRun, ctx: Mapping[str, Any]) -> Asker:
    """The chat's member, when they wrote the turn themselves, told by id, and
    nobody was withheld (`runtime.person.wrote_the_turn`). Two different names
    on one turn are doubt."""
    names = {ctx[key] for key in PERSON_KEYS if present(ctx.get(key))}
    session_id = uuid_or_none(ctx.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id is not None else None
    if (
        len(names) > 1
        or session is None
        or session.tenant_id != run.tenant_id
        or not wrote_the_turn(ctx, session.member_id)
    ):
        return UNIDENTIFIED
    return await member_asker(db, run.tenant_id, session.member_id)


async def _stamped(db: AsyncSession, tenant_id: uuid.UUID, stamp: object) -> Asker:
    if not isinstance(stamp, Mapping):
        return UNIDENTIFIED
    kind, outside = stamp.get("kind"), stamp.get("outside", False)
    if outside is not False:
        return OUTSIDE if outside is True and kind == "unidentified" else UNIDENTIFIED
    if kind == "automatic":
        return AUTOMATIC
    if kind == "person":
        return await member_asker(db, tenant_id, stamp.get("member_id"))
    return UNIDENTIFIED


async def member_asker(db: AsyncSession, tenant_id: uuid.UUID, raw: object) -> Asker:
    """The live member of the organisation with this id, else nobody."""
    member_id = await _active(db, tenant_id, uuid_or_none(raw))
    return Asker("person", member_id) if member_id is not None else UNIDENTIFIED


async def subject_asker(db: AsyncSession, tenant_id: uuid.UUID, subject: str) -> Asker:
    """The live member of the organisation with this subject, else nobody."""
    # Deferred: scope loads the permission catalogue.
    from oc8.authz.scope import _member_by_subject

    member = await _member_by_subject(db, tenant_id, subject)
    return Asker("person", member.id) if member is not None else UNIDENTIFIED
