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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.context import BATCH_SOURCE
from oc8.collab.flow_context import FLOW_ASKER_KEY, FLOW_SOURCE, TRIGGER_ID_KEY
from oc8.connections.acting import ACTING_PERSON_WITHHELD, _active
from oc8.connections.causal import causal_ancestors, causal_root, has_causal_link
from oc8.ids import uuid_or_none
from oc8.runtime.busy import is_conversation_key
from oc8.runtime.person import PERSON_KEYS, present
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


async def resolve_asker(db: AsyncSession, run: m.AgentRun) -> Asker:
    """The person `run` answers to, `automatic`, or `unidentified`.

    Work nobody asked for answers to whoever wrote into it, or into a run it
    comes from, since: one member, else nobody. Everybody else's run stays
    theirs, whoever writes."""
    asker = await _cause(db, run)
    if asker.kind != "automatic":
        return asker
    marks = [_context(run).get(TEXT_AUTHORS_KEY)]
    async for ancestor in causal_ancestors(db, run):
        marks.append(_context(ancestor).get(TEXT_AUTHORS_KEY))
    return await _written_by(db, run.tenant_id, marks)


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


async def narrow_flow(db: AsyncSession, run: m.FlowRun, work: Iterable[Asker]) -> None:
    """Let the rest of `run` answer to whoever `work` that fed it came to
    answer to: a person wrote into an automatic flow's stage, and what the
    stage made of it goes on to the later ones. Never widens. The caller holds
    the run's lock."""
    before = asker = await flow_run_asker(db, run)
    for other in work:
        if asker.kind == "automatic":
            asker = other
        elif asker.kind == "person" and other not in (asker, AUTOMATIC):
            # `automatic`: work that started before the flow was narrowed.
            asker = UNIDENTIFIED
    if asker != before:
        run.context = {**(run.context or {}), FLOW_ASKER_KEY: asker_stamp(asker)[ASKER_KEY]}
        # The caller's next read of the row (`populate_existing`) would drop it.
        await db.flush()


def _context(run: m.AgentRun) -> Mapping[str, Any]:
    return run.context if isinstance(run.context, dict) else {}


async def _chat_asker(db: AsyncSession, run: m.AgentRun, ctx: Mapping[str, Any]) -> Asker:
    """The chat's member, when everybody the turn names is them. The marker
    covers what the names do not: the member had somebody else's words
    answered again (`chat.service._acting_person`)."""
    session_id = uuid_or_none(ctx.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id is not None else None
    if session is None or session.tenant_id != run.tenant_id or ctx.get(ACTING_PERSON_WITHHELD):
        return UNIDENTIFIED
    owner = await db.get(m.OrgMember, session.member_id)
    named = [ctx[key] for key in PERSON_KEYS if present(ctx.get(key))]
    if owner is None or any(name != owner.subject for name in named):
        return UNIDENTIFIED
    return await member_asker(db, run.tenant_id, owner.id)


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
