"""Which data a run read, so that what it leaves behind can inherit it.

A run keeps entries in `context["data_areas"]`, a note in its metadata under
the same key, and a file in `data_rights` those its run had when it was kept:

* `<system>:<area>`: read under a login everybody shares;
* `<system>:?`: such a read whose area nobody can tell;
* `<system>:member:<member id>`: read on that member's own login, so only they
  are known to be allowed to see it; and nobody while an administrator blocks the
  system (`closed_entries`).

* `oc8/outside:words` (`OUTSIDE_WORDS`): it holds what somebody outside the
  organisation wrote. That limits nobody inside; only another one outside, whom
  nothing is released to (`results.recallable`), never gets it.

* `oc8/private:words` (`PRIVATE_WORDS`): it holds what somebody said in a private
  conversation, or may (`data_rights.private_work`). That limits nobody at all;
  only what others read is not written out of it (`world.notes`).

* `oc8/directory:people` (`COLLEAGUES`): it holds what the directory told of
  colleagues, a colleague's words or name out of the map (`world.read`), or why
  somebody said no to a call or how they answered a question. That
  limits nobody inside; whoever may be outside never gets it.

* `oc8/knowledge:confidential`, `oc8/knowledge:restricted` (`KNOWLEDGE_MARKS`): it
  holds knowledge of that class, by the strictest label of what was read. That limits
  nobody who may see the work; only a messenger must be cleared for it
  (`channels.replies`).

`<system>` is the system itself (`system_key`), never its name, which another
one may have later. Entries are only ever added: a database trigger (migration
0186) keeps them through every write of a run's whole context. Who may see what
carries them says `data_rights.results`.

`context["data_areas_read_by"]` says, beside the entries of systems, which agent
read each: a release of that agent may open what it read itself
(`results.Sight`), never what another one did.

`context["data_areas_unasked"]` marks a run that read some of it for nobody's
rights (a schedule's, an outside conversation's): whoever it belongs to was not
judged for what it holds, and is a reader like any other.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import (
    CTE,
    Boolean,
    ColumnElement,
    Select,
    Text,
    Uuid,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.runs import runs_of_rows
from oc8.connections.causal import DECISION_OF_KEY
from oc8.data_rights.releases import (
    Released,
    agents_released_in_full,
    live_member,
    released_by_name,
    system_of,
    team_departments,
)
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker

AREAS_KEY: Final = "data_areas"
UNASKED_KEY: Final = "data_areas_unasked"
#: `<agent id> <entry>` for each entry under a login everybody shares.
READ_BY_KEY: Final = "data_areas_read_by"
#: The reader of what nobody can tell the reader of, or what was read on a
#: member's own login: no agent, so no agent's release opens it.
_NO_AGENT: Final = uuid.UUID(int=0)
_AGENT_ID_LENGTH: Final = 36
#: In an `answers` part of a chat message: the run whose questions it repeats.
ASKED_BY_RUN: Final = "runId"
_ASKED_BY: Final = f'$[*] ? (@.type == "answers").{ASKED_BY_RUN}'
#: In a flow run's context: both keys of the run whose ending started it.
FLOW_AREAS_KEY: Final = "__data_areas"
#: The area of a read nobody could place.
UNPLACED: Final = "?"
#: The entry of work somebody outside started: their words are its task. Of no
#: system, so no release is needed to see it.
OUTSIDE_WORDS: Final = "oc8/outside:words"
#: The entry of what may hold words out of a private conversation. Of no system,
#: and it withholds nothing.
PRIVATE_WORDS: Final = "oc8/private:words"
#: The entry of what the directory told of colleagues (`world.colleagues`), and of
#: what the map told of them. Of no system: who may not look there still sees the
#: work of who may.
COLLEAGUES: Final = "oc8/directory:people"
#: The entries of what holds knowledge above the usual class. Of no system, and they
#: withhold nothing from who sees the work.
CONFIDENTIAL_KNOWLEDGE: Final = "oc8/knowledge:confidential"
RESTRICTED_KNOWLEDGE: Final = "oc8/knowledge:restricted"
KNOWLEDGE_MARKS: Final = frozenset({CONFIDENTIAL_KNOWLEDGE, RESTRICTED_KNOWLEDGE})
#: In a run's context: its entries would say if it held such knowledge
#: (`RunRepository.create`), and so in what `FLOW_AREAS_KEY` holds. One without it is
#: older than these entries.
SAYS_KNOWLEDGE_KEY: Final = "says_knowledge"
_OF_NO_SYSTEM: Final = frozenset({OUTSIDE_WORDS, PRIVATE_WORDS, COLLEAGUES}) | KNOWLEDGE_MARKS
#: Those that limit nobody, not even who is outside: `recallable` asks for no more.
_LIMIT_NOBODY: Final = frozenset({PRIVATE_WORDS}) | KNOWLEDGE_MARKS
#: In the context a run is made with: its task quotes what a colleague wrote.
COLLEAGUES_KEY: Final = "colleagues_words"
#: In what `FLOW_AREAS_KEY` holds: it would say if it had `PRIVATE_WORDS`.
_SAYS_PRIVATE_KEY: Final = "says_private_words"
#: In what `FLOW_AREAS_KEY` holds: the agents whose runs read it.
_AGENTS_KEY: Final = "agents"
#: The mark of a run that read nothing.
NOTHING_READ: Final[ColumnElement[Any]] = literal_column("'{}'::jsonb")
_MEMBERS_OWN = re.compile(r"(?s).*:member:([0-9a-f-]{36})")


def run_mark() -> ColumnElement[Any]:
    """What the checks here read of `m.AgentRun.context`, for a query: the
    entries, who read them and for whom, and whose run it is (`runtime.person`).
    Empty for a run that read nothing. One without a mark, as long as migration
    0189 has not come to it, says it by its context."""
    return func.coalesce(m.AgentRun.data_mark, m.AgentRun.context, type_=JSONB)


def run_is_marked() -> ColumnElement[bool]:
    """The queried run read something. The first condition is a partial index's
    (migration 0189), which also holds the runs without a mark."""
    mark, context = m.AgentRun.data_mark.expression, m.AgentRun.context.expression
    return and_(
        mark.is_distinct_from(NOTHING_READ),
        or_(mark.is_not(None), context.has_key(AREAS_KEY)),
    )


def system_key(conn: m.McpConnection) -> str:
    """Which system a connection is of, as releases tell them apart: the capa
    and its connection key, or a server added by hand; for anything a capa on
    disk did not make also where it points, as a new target ends its releases
    (`data_rights.systems`)."""
    from oc8.data_rights.systems import is_shipped, target_of

    key = "/".join(system_of(conn))
    if is_shipped(conn):
        return key
    target = "\n".join(sorted(target_of(conn)))
    return f"{key}#{hashlib.sha256(target.encode()).hexdigest()[:16]}"


def entries_of(stored: Mapping[str, Any] | None) -> frozenset[str]:
    """The entries of a run's context or a note's metadata."""
    entries = (stored or {}).get(AREAS_KEY)
    return frozenset(map(str, entries)) if isinstance(entries, list) else frozenset()


def of_systems(entries: Collection[str]) -> frozenset[str]:
    """Those that somebody of the organisation may not be allowed to see."""
    return frozenset(entries) - _OF_NO_SYSTEM


def readers_of(stored: Mapping[str, Any] | None) -> frozenset[str]:
    """What `READ_BY_KEY` says in a run's context or a note's metadata; of an
    entry it says nothing of, that no known agent read it."""
    listed = (stored or {}).get(READ_BY_KEY)
    readers = frozenset(map(str, listed)) if isinstance(listed, list) else frozenset()
    return readers | read_by(None, entries_of(stored) - {reader_and_entry(r)[1] for r in readers})


def read_by(agent_id: uuid.UUID | None, entries: Iterable[str]) -> frozenset[str]:
    """That the agent read them, for those a release can be about."""
    return frozenset(f"{agent_id or _NO_AGENT} {entry}" for entry in entries if of_a_release(entry))


def reader_and_entry(said: str) -> tuple[uuid.UUID | None, str]:
    return uuid_or_none(said[:_AGENT_ID_LENGTH]), said[_AGENT_ID_LENGTH + 1 :]


def of_a_release(entry: str) -> bool:
    """Whether a release decides who sees it: no member's own, and of a system."""
    return entry not in _OF_NO_SYSTEM and member_of(entry) is None


def is_unasked(stored: Mapping[str, Any] | None) -> bool:
    """Whether some of it was read for nobody's rights."""
    return (stored or {}).get(UNASKED_KEY) is True


def stored_mark(stored: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What a run's context says of what it read, for a file to carry."""
    entries = entries_of(stored)
    if not entries:
        return None
    readers = readers_of(stored)
    return {
        AREAS_KEY: sorted(entries),
        **({READ_BY_KEY: sorted(readers)} if readers else {}),
        **({UNASKED_KEY: True} if is_unasked(stored) else {}),
    }


def member_of(entry: str) -> uuid.UUID | None:
    """The member on whose own login the entry was read."""
    found = _MEMBERS_OWN.fullmatch(entry)
    return uuid_or_none(found[1]) if found else None


def area_of(entry: str) -> tuple[str, frozenset[str] | None]:
    """The system and area of an entry that is no member's own. None: a read
    nobody could place."""
    system, _, area = entry.rpartition(":")
    return system, None if area == UNPLACED else frozenset({area})


def entries_in(system: str, areas: Collection[str], owner: uuid.UUID | None) -> frozenset[str]:
    """The entries of a read of `areas` (empty: nobody can tell which) of the system, or on
    `owner`'s own login."""
    if owner is not None:
        return frozenset({f"{system}:member:{owner}"})
    return frozenset(f"{system}:{area}" for area in areas or {UNPLACED})


def system_in(entry: str) -> str:
    """The system an entry is of (`system_key`)."""
    own = member_of(entry)
    return entry.removesuffix(f":member:{own}") if own is not None else area_of(entry)[0]


async def closed_entries(
    db: AsyncSession, tenant_id: uuid.UUID, entries: Collection[str]
) -> frozenset[str]:
    """Those read on some member's own login in a system an administrator blocked since: they
    are shown and told to nobody, not even to that member, while the block lasts. What was
    read on a login of the organisation is none of them (`connections.blocked`)."""
    # Deferred: the connections package imports this one.
    from oc8.connections.blocked import blocked_among

    system_of_entry = {one: system_in(one) for one in entries if member_of(one) is not None}
    closed = await blocked_among(db, tenant_id, set(system_of_entry.values()))
    return frozenset(entry for entry, system in system_of_entry.items() if system in closed)


async def note_areas(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    tool_key: str,
    areas: frozenset[str],
    own_account: bool,
    owner: uuid.UUID | None = None,
    members_login: bool = False,
    unasked: bool = False,
) -> None:
    """Record that `run` touches `areas` (empty: nobody can tell which) of the
    system `tool_key` (`system_key`). `own_account`: on a member's own login,
    `owner`'s or else the asking person's. `members_login`: noted by area, but
    read on a login that is some member's. `unasked`: for nobody's rights. An
    error blocks the call but not the run: this writes in a savepoint."""
    if own_account:
        if owner is None:
            # Deferred: it loads the connections package, which imports this one.
            from oc8.data_rights.asker import resolve_asker

            owner = (await resolve_asker(db, run)).member_id
        if owner is None:
            raise ValueError("an own login of nobody")
    else:
        owner = None
    entries = entries_in(tool_key, areas, owner)
    readers = read_by(None if members_login else run.agent_id, entries)
    await take_over(db, run, entries, readers=readers, unasked=unasked)


def _said_of(entries: Collection[str], readers: Collection[str]) -> frozenset[str]:
    """What `readers` say of `entries`, as `readers_of`."""
    known = [said for said in readers if reader_and_entry(said)[1] in entries]
    return readers_of({AREAS_KEY: list(entries), READ_BY_KEY: known})


def adds_to(
    held: Mapping[str, Any] | None,
    entries: Collection[str],
    *,
    readers: Collection[str] = (),
    unasked: bool = False,
) -> bool:
    """Whether a run whose context is `held` would be marked with more by taking this over."""
    return bool(entries) and (
        not set(entries) <= entries_of(held)
        or not _said_of(entries, readers) <= readers_of(held)
        or (unasked and not is_unasked(held))
    )


async def take_over(
    db: AsyncSession,
    run: m.AgentRun,
    entries: Collection[str],
    *,
    readers: Collection[str] = (),
    unasked: bool = False,
) -> None:
    """Add `entries` to the run's, in a savepoint, with what is known of who
    read them (`READ_BY_KEY`)."""
    from oc8.data_rights.pins import less_oscars_own
    from oc8.runtime.run_context import append_data_areas

    entries = await less_oscars_own(db, run, entries)
    if not adds_to(run.context, entries, readers=readers, unasked=unasked):
        return
    said = _said_of(entries, readers)
    held = readers_of(run.context)
    await db.flush()
    # On the connection: rolling back one of the session's would expire every
    # object the caller holds.
    async with (await db.connection()).begin_nested():
        # `held` too: what the run says no reader of gets none of the new ones.
        said |= held
        await append_data_areas(db, run, sorted(entries), readers=sorted(said), unasked=unasked)


async def note_knowledge(db: AsyncSession, run: m.AgentRun, *labels: str | None) -> None:
    """Record the class of knowledge `run` is told, the strictest of `labels`: before
    the model gets a word of it."""
    # Deferred: the knowledge package imports this one.
    from oc8.knowledge.embedding_policy import strictest

    found = strictest(*labels)
    if found == "confidential":
        await take_over(db, run, {CONFIDENTIAL_KNOWLEDGE}, readers=())
    elif found == "restricted":
        await take_over(db, run, {RESTRICTED_KNOWLEDGE}, readers=())


async def knowledge_not_said(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None]
) -> frozenset[str]:
    """What these runs may hold of such knowledge without saying so: they are older than
    its entries, or gone."""
    return await knowledge_there_is(db) if await silent_runs(db, run_ids) else frozenset()


async def silent_runs(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None]
) -> frozenset[uuid.UUID]:
    """Those of these runs that do not say what they hold of labelled knowledge."""
    ids = frozenset(run_id for run_id in run_ids if run_id is not None)
    if not ids:
        return ids
    says = await db.scalars(
        select(m.AgentRun.id).where(
            one_of(m.AgentRun.id, ids), m.AgentRun.context[SAYS_KNOWLEDGE_KEY].astext == "true"
        )
    )
    return ids - set(says)


async def knowledge_there_is(db: AsyncSession) -> frozenset[str]:
    """The entries of what the organisation has of such knowledge: what older work may
    hold, as nobody can tell what it read. What is deleted counts too, and a remote index,
    as it may label its hits itself."""
    # Deferred: the knowledge package imports this one.
    from oc8.knowledge.chunks import passage_labelled

    base, source = m.KnowledgeBase, m.DataSource
    there = select(
        or_(
            exists().where(
                or_(base.classification == "confidential", base.index_type != "internal")
            ),
            exists().where(source.classification == "confidential"),
            # By itself: it keeps its label when its base or source gets a lower one.
            passage_labelled("confidential"),
        ),
        or_(
            exists().where(or_(base.classification == "restricted", base.local_only)),
            exists().where(source.classification == "restricted"),
            passage_labelled("restricted"),
        ),
    )
    confidential, restricted = (await db.execute(there)).one()
    return frozenset(
        ({CONFIDENTIAL_KNOWLEDGE} if confidential else set())
        | ({RESTRICTED_KNOWLEDGE} if restricted else set())
    )


async def take_over_private_words(db: AsyncSession, run: m.AgentRun) -> None:
    """`run` is told words out of a private conversation."""
    await take_over(db, run, TOLD_IN_PRIVATE.entries, readers=())


def without_private_words(stored: dict[str, Any] | None) -> dict[str, Any] | None:
    """The mark of what tells no words of the run."""
    entries = entries_of(stored) - {PRIVATE_WORDS}
    return Mark(entries, is_unasked(stored), readers=readers_of(stored)).kept()


def with_private_words(stored: object) -> dict[str, Any]:
    """The mark of a flow run (`FLOW_AREAS_KEY`) that was told such words."""
    return _said_as_before(stored, mark_of(stored) | TOLD_IN_PRIVATE, SAYS_KNOWLEDGE_KEY)


def with_colleagues_words(stored: object) -> dict[str, Any]:
    """The mark of a flow run (`FLOW_AREAS_KEY`) that was told what a colleague wrote. One
    that did not say whether it has `PRIVATE_WORDS` still does not."""
    mark = mark_of(stored) | Mark(frozenset({COLLEAGUES}))
    return _said_as_before(stored, mark, _SAYS_PRIVATE_KEY, SAYS_KNOWLEDGE_KEY)


def _said_as_before(stored: object, mark: Mark, *keys: str) -> dict[str, Any]:
    """`mark` as a flow run keeps it, claiming by `keys` only what `stored` did."""
    said = stored if isinstance(stored, Mapping) else {}
    return {key: value for key, value in mark.stored().items() if key not in keys or said.get(key)}


async def store_notes(db: AsyncSession, run: m.AgentRun) -> None:
    """Commit what was noted, before a request calls the tool: a note holds the
    run's row, and whoever stops the run or answers it must not wait for a
    foreign system. Also when this request had nothing to add but holds the row
    for another reason: of two identical calls one would then wait for the run
    and the other for the approval. Not for the in-process engine, whose leg is
    one transaction."""
    from oc8.runtime.run_context import holds_run_row

    if not entries_of(run.context) or not holds_run_row(db):
        return
    await db.commit()
    # The tenant is bound per transaction.
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(run.tenant_id)}
    )


#: How far up from a run the one that started its work is looked for.
_MAX_LINKS: Final = 12
_A_UUID: Final = "^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
#: Work of these is started by a member or the clock, whoever it answers to.
_INSIDE_SOURCES: Final = ("chat", "manual", "cron", "rehearsal")


def _link() -> ColumnElement[Any]:
    """The run `m.AgentRun` goes on from (`connections.causal`), as text."""
    context = m.AgentRun.context
    return func.coalesce(
        func.nullif(context["wake_of_run_id"].astext, ""),
        func.nullif(context["parent_run_id"].astext, ""),
        case((m.AgentRun.source == "decision", context[DECISION_OF_KEY].astext)),
    )


def chain_up(*where: ColumnElement[bool]) -> CTE:
    """Each run `where` admits (`owner`) with itself and every run it goes on
    from (`at`), decisions included."""
    first = select(m.AgentRun.id.label("owner"), m.AgentRun.id.label("at"))
    up = first.where(*where).add_columns(literal(0).label("hops")).cte(recursive=True)
    link = _link()
    # A `CASE`, as a condition may be tested after the cast.
    linked = cast(case((link.regexp_match(_A_UUID), link)), Uuid)
    return up.union(
        select(up.c.owner, linked, up.c.hops + 1)
        .join(m.AgentRun, m.AgentRun.id == up.c.at)
        .where(up.c.hops < _MAX_LINKS, linked.is_not(None))
    )


def goes_on_from_none() -> ColumnElement[bool]:
    """The queried run is the top of its chain. One without a top (`chain_up`)
    is broken, or longer than anybody looks."""
    return _link().is_(None)


def started_inside(*where: ColumnElement[bool]) -> Select[Any]:
    """The ids of the runs `where` admits whose work surely was not started by
    somebody outside, as the run at the top of their chain shows. Not one whose
    chain ends in a run that is gone, nor one from before runs said who asked."""
    from oc8.data_rights.asker import ASKER_KEY, STAMPED_SOURCES

    up = chain_up(*where)
    return (
        select(up.c.owner)
        .join(m.AgentRun, m.AgentRun.id == up.c.at)
        .where(
            goes_on_from_none(),
            or_(
                m.AgentRun.source.in_(_INSIDE_SOURCES),
                and_(
                    m.AgentRun.source.in_(STAMPED_SOURCES),
                    m.AgentRun.context[ASKER_KEY]["kind"].astext.in_(("person", "automatic")),
                ),
            ),
        )
    )


async def run_entries(db: AsyncSession, run_ids: Iterable[uuid.UUID | None]) -> frozenset[str]:
    """The entries of these runs together, as stored now. One that is older than
    `OUTSIDE_WORDS`, or gone, counts by who started it (`started_inside`), one
    older than `PRIVATE_WORDS`, or gone, as holding them, and one older than
    `KNOWLEDGE_MARKS`, or gone, as holding what there is (`knowledge_not_said`)."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids:
        return frozenset()
    these = one_of(m.AgentRun.id, ids)
    entries = await distinct_entries(db, run_mark(), run_is_marked(), these)
    if OUTSIDE_WORDS not in entries and ids - set(await db.scalars(started_inside(these))):
        entries |= {OUTSIDE_WORDS}
    if PRIVATE_WORDS not in entries:
        say = select(m.AgentRun.id).where(these, m.AgentRun.says_private_words.is_(True))
        if ids - set(await db.scalars(say)):
            entries |= {PRIVATE_WORDS}
    if not entries >= KNOWLEDGE_MARKS:
        entries |= await knowledge_not_said(db, ids)
    return entries


async def distinct_entries(
    db: AsyncSession, stored: ColumnElement[Any], *where: ColumnElement[bool]
) -> frozenset[str]:
    """Every entry in the JSON column `stored` of the rows `where` admits."""
    entries = stored[AREAS_KEY]
    return frozenset(
        await db.scalars(
            select(func.jsonb_array_elements_text(entries))
            .where(*where, func.jsonb_typeof(entries) == "array")
            .distinct()
        )
    )


def holds_only(stored: ColumnElement[Any], allowed: Collection[str]) -> ColumnElement[bool]:
    """The queried row has no entry beside `allowed` that limits anybody."""
    return _is_within(stored, {*allowed, *_LIMIT_NOBODY})


def _is_within(stored: ColumnElement[Any], entries: Collection[str]) -> ColumnElement[bool]:
    held = func.coalesce(stored[AREAS_KEY], cast([], JSONB))
    return held.op("<@")(cast(sorted(entries), JSONB)).is_(True)


def holds_no_more(
    stored: ColumnElement[Any], entries: Collection[str], readers: Collection[str]
) -> ColumnElement[bool]:
    """The queried row holds nothing beside `entries`, and says of each that
    only `readers` (`READ_BY_KEY`) read it: work that holds these may use it
    without taking over what it holds."""
    none = cast([], JSONB)
    held = func.coalesce(stored[AREAS_KEY], none)
    said = func.coalesce(stored[READ_BY_KEY], none)
    by: dict[str, list[ColumnElement[bool]]] = {
        entry: [] for entry in filter(of_a_release, entries)
    }
    for reader in sorted(readers):
        if (entry := reader_and_entry(reader)[1]) in by:
            by[entry].append(said.op("?", return_type=Boolean)(reader))
    return and_(
        _is_within(stored, entries),
        said.op("<@")(cast(sorted(readers), JSONB)).is_(True),
        *(
            or_(not_(held.op("?", return_type=Boolean)(entry)), *known)
            for entry, known in by.items()
        ),
    )


@dataclass(frozen=True)
class Mark:
    """What a piece of work holds: its entries, whether some were read for
    nobody's rights, the agents whose runs hold them, and which agent read
    which (`READ_BY_KEY`)."""

    entries: frozenset[str] = frozenset()
    unasked: bool = False
    agents: frozenset[uuid.UUID] = frozenset()
    readers: frozenset[str] = frozenset()

    def __or__(self, other: Mark) -> Mark:
        return Mark(
            self.entries | other.entries,
            self.unasked or other.unasked,
            self.agents | other.agents,
            self.readers | other.readers,
        )

    def kept(self) -> dict[str, Any] | None:
        """What the rows of a run's write carry."""
        return stored_mark(
            {
                AREAS_KEY: sorted(self.entries),
                READ_BY_KEY: sorted(self.readers),
                UNASKED_KEY: self.unasked,
            }
        )

    def stored(self) -> dict[str, Any]:
        """What a flow run keeps of it (`FLOW_AREAS_KEY`)."""
        return {
            AREAS_KEY: sorted(self.entries),
            _AGENTS_KEY: sorted(map(str, self.agents)),
            _SAYS_PRIVATE_KEY: True,
            SAYS_KNOWLEDGE_KEY: True,
            **({READ_BY_KEY: sorted(self.readers)} if self.readers else {}),
            **({UNASKED_KEY: True} if self.unasked else {}),
        }


NO_MARK: Final = Mark()
TOLD_IN_PRIVATE: Final = Mark(frozenset({PRIVATE_WORDS}), readers=frozenset())


def mark_of(stored: object) -> Mark:
    """The mark a flow run keeps under `FLOW_AREAS_KEY`."""
    if not isinstance(stored, Mapping):
        return NO_MARK
    named = (uuid_or_none(agent) for agent in stored.get(_AGENTS_KEY) or [])
    agents = frozenset(agent for agent in named if agent is not None)
    return Mark(entries_of(stored), is_unasked(stored), agents, readers_of(stored))


async def runs_mark(db: AsyncSession, run_ids: Iterable[uuid.UUID | None]) -> Mark:
    """The mark of these runs together, as stored now."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    entries = await run_entries(db, ids)
    if not entries:
        return NO_MARK
    unasked = run_mark()[UNASKED_KEY].astext.is_not_distinct_from("true")
    rows = await db.execute(
        select(m.AgentRun.agent_id, func.bool_or(unasked))
        # An agent that only heard private words, or of colleagues, read nothing.
        .where(
            one_of(m.AgentRun.id, ids),
            run_is_marked(),
            not_(holds_only(run_mark(), {COLLEAGUES})),
        )
        .group_by(m.AgentRun.agent_id)
    )
    by_agent = {agent_id: bool(some) for agent_id, some in rows}
    return Mark(
        entries, any(by_agent.values()), frozenset(by_agent), await run_readers(db, ids, entries)
    )


async def run_readers(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None], entries: Collection[str]
) -> frozenset[str]:
    """Which agent read which of the runs' `entries` (`READ_BY_KEY`)."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids or not any(map(of_a_release, entries)):
        return frozenset()
    keys = (AREAS_KEY, READ_BY_KEY)
    # By run: one that says no reader of an entry another run names one of
    # still holds it with none.
    rows = await db.execute(
        select(*(run_mark()[key] for key in keys))
        .where(one_of(m.AgentRun.id, ids), run_is_marked())
        .distinct()
    )
    return frozenset().union(*(readers_of(dict(zip(keys, row, strict=True))) for row in rows))


async def flow_mark(db: AsyncSession, flow_run: m.FlowRun) -> Mark:
    """The mark of a flow run: the event that started it, and its stages. One
    from before events were marked goes by who was behind it."""
    from oc8.collab.flow_context import TRIGGER_ID_KEY
    from oc8.data_rights.asker import flow_run_asker

    ctx = flow_run.context or {}
    mark = mark_of(ctx.get(FLOW_AREAS_KEY))
    by_event = flow_run.started_by_trigger_id is not None or TRIGGER_ID_KEY in ctx
    if by_event and (await flow_run_asker(db, flow_run)).kind == "unidentified":
        mark |= Mark(frozenset({OUTSIDE_WORDS}))
    if by_event and not (ctx.get(FLOW_AREAS_KEY) or {}).get(_SAYS_PRIVATE_KEY):
        mark |= TOLD_IN_PRIVATE
    if by_event and not (ctx.get(FLOW_AREAS_KEY) or {}).get(SAYS_KNOWLEDGE_KEY):
        mark |= Mark(await knowledge_there_is(db), readers=frozenset())
    # The named ones too: `flow_agent_runs` leaves out one that is gone.
    return mark | await runs_mark(db, await flow_agent_runs(db, flow_run) | named_runs(ctx))


async def inherit_areas(db: AsyncSession, run: m.AgentRun) -> None:
    """Take over the mark of whatever `run` was told: the message from outside
    that started it, the runs it goes on from, the answers in its chat or
    messenger conversation, what is pinned to its turn, the stages of its flow
    before it, the runs or the flow behind the handoff it works on, a colleague's
    answer it carries out, and whether it is of a private conversation itself. Called when
    a run is made, as its task already quotes them, and when a leg starts."""
    from oc8.connections.causal import causal_ancestors
    from oc8.data_rights.pins import handed_on_in_chat, less_oscars_own, told_by_pins
    from oc8.data_rights.private_work import begins_in_private

    ctx = run.context if isinstance(run.context, dict) else {}
    told_by: set[uuid.UUID | None] = set()
    # What Oscar's runs go on from reaches the work he hands on through him.
    through_oscar = Mark()
    oscars: m.AgentRun | None = None
    async for ancestor in causal_ancestors(db, run, through_decisions=True):
        if oscars is None:
            told_by.add(ancestor.id)
        else:
            mark = await runs_mark(db, [ancestor.id])
            handed_on = await less_oscars_own(db, oscars, mark.entries)
            through_oscar |= dataclasses.replace(mark, entries=frozenset(handed_on))
        agent = await db.get(m.Agent, ancestor.agent_id)
        if agent is not None and agent.is_tenant_assistant:
            oscars = ancestor
    handed_by, flows = await handed_to(db, run)
    told_by |= handed_by | await _runs_told_in_conversation(db, run)
    told = through_oscar | await runs_mark(db, told_by - {run.id})
    for flow_run_id in flows:
        flow_run = await db.get(m.FlowRun, flow_run_id)
        if flow_run is not None and flow_run.tenant_id == run.tenant_id:
            told |= await flow_mark(db, flow_run)
        else:  # gone, with whatever started it
            told |= Mark(frozenset({OUTSIDE_WORDS})) | TOLD_IN_PRIVATE
    if (session_id := uuid_or_none(ctx.get("chat_session_id"))) is not None:
        pinned = await told_by_pins(db, run)
        in_chat = await _runs_told_in_chat(db, run, session_id) | pinned.runs
        # The chat's member was shown all of it, whoever it was read for.
        entries = await run_entries(db, in_chat - {run.id})
        told |= Mark(
            frozenset(await handed_on_in_chat(db, session_id, entries) | pinned.entries),
            readers=await run_readers(db, in_chat - {run.id}, entries) | pinned.readers,
        )
    told |= await _told_from_outside(db, run)
    if ctx.get(COLLEAGUES_KEY):
        told |= Mark(frozenset({COLLEAGUES}))
    if await begins_in_private(db, run):
        told |= TOLD_IN_PRIVATE
    if told.entries:
        await take_over(db, run, told.entries, readers=told.readers, unasked=told.unasked)


async def handed_to(
    db: AsyncSession, run: m.AgentRun
) -> tuple[frozenset[uuid.UUID], frozenset[uuid.UUID]]:
    """The runs behind the handoff `run` works on, and the flow runs it is a
    stage of or was handed its work by."""
    from oc8.collab.flow_context import FLOW_ROOT_KEY

    ctx = run.context if isinstance(run.context, dict) else {}
    runs: set[uuid.UUID] = set()
    flows = {uuid_or_none(ctx.get(FLOW_ROOT_KEY))}
    if run.task_id is not None and run.source == "handoff":
        handed = m.Handoff.tenant_id == run.tenant_id, m.Handoff.target_task_id == run.task_id
        runs |= set(
            await db.scalars(
                select(m.AgentRun.id)
                .join(m.Handoff, m.Handoff.source_task_id == m.AgentRun.task_id)
                .where(*handed)
            )
        )
        flows |= set(await db.scalars(select(m.Handoff.flow_run_id).where(*handed)))
    return frozenset(runs), frozenset(flow for flow in flows if flow is not None)


async def _told_from_outside(db: AsyncSession, run: m.AgentRun) -> Mark:
    """The mark of a run whose work somebody outside started: their words are
    in its task, and a message is content of the system it came in through."""
    from oc8.data_rights.conversation import ORIGIN_KEY, origin_mark

    if not await told_from_outside(db, run):
        return NO_MARK
    origin = (run.context or {}).get(ORIGIN_KEY) if run.source == "event" else None
    return Mark(frozenset({OUTSIDE_WORDS})) | await origin_mark(db, origin, run.agent_id)


async def told_from_outside(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether the work of `run` is what somebody outside asked for, or may be."""
    return run.id not in set(await db.scalars(started_inside(one_of(m.AgentRun.id, [run.id]))))


async def may_be_outside(db: AsyncSession, asker: Asker, run: m.AgentRun | None) -> bool:
    """Whether what `run` reads for `asker` may reach somebody outside: the
    same doubt as when it writes (`told_from_outside`)."""
    if asker.kind != "unidentified":
        return False
    return asker.outside or run is None or await told_from_outside(db, run)


async def hand_up(db: AsyncSession, finished: m.AgentRun) -> None:
    """Give the run that delegated `finished` its mark. One that is executing
    right now is left alone: it reads the result only in its wake-up, which
    inherits it (`inherit_areas`)."""
    parent_id = uuid_or_none((finished.context or {}).get("parent_run_id"))
    mark = await runs_mark(db, [finished.id])
    if parent_id is None or not mark.entries:
        return
    parent = await db.scalar(
        select(m.AgentRun)
        .where(m.AgentRun.id == parent_id, m.AgentRun.tenant_id == finished.tenant_id)
        .with_for_update(skip_locked=True)
    )
    if parent is not None:
        await take_over(db, parent, mark.entries, readers=mark.readers, unasked=mark.unasked)


async def inherit_from_files(db: AsyncSession, run: m.AgentRun, file_ids: Iterable[Any]) -> None:
    """Take over the entries of these files, of the other runs that made them
    and of Oscar's chat they are from (`pins`), before `run` reads or sends one.
    For whom those read does not count: whoever `run` answers to was judged for
    the file (`results.recallable`)."""
    from oc8.data_rights.asker import resolve_asker
    from oc8.data_rights.pins import told_by_files

    ids = {file_id for raw in file_ids if (file_id := uuid_or_none(raw)) is not None}
    if not ids:
        return
    files = list(
        await db.scalars(
            select(m.FileAttachment).where(
                m.FileAttachment.id.in_(ids),
                m.FileAttachment.tenant_id == run.tenant_id,
                m.FileAttachment.owner_type.in_(("agent_run", "chat_message")),
                m.FileAttachment.owner_id != run.id,
            )
        )
    )
    made_by = [file.owner_id for file in files if file.owner_type == "agent_run"]
    entries = await run_entries(db, made_by) | await told_by_files(db, run, files)
    readers = await run_readers(db, made_by, entries)
    entries = entries.union(*(entries_of(file.data_rights) for file in files))
    readers = readers.union(*(readers_of(file.data_rights) for file in files))
    if entries:
        asker = await resolve_asker(db, run)
        await take_over(db, run, entries, readers=readers, unasked=asker.unasked)


async def runs_behind(db: AsyncSession, *where: ColumnElement[bool]) -> dict[uuid.UUID, uuid.UUID]:
    """By chat message `where` admits, the run whose content it holds: the one
    that wrote it, or the one whose questions it answers."""
    asked_by = func.jsonb_path_query_first(
        m.ChatMessage.parts, cast(_ASKED_BY, JSONPATH), type_=JSONB
    )
    rows = await db.execute(select(m.ChatMessage.id, m.ChatMessage.run_id, asked_by).where(*where))
    behind = {message_id: run_id or uuid_or_none(asked) for message_id, run_id, asked in rows}
    return {message_id: run_id for message_id, run_id in behind.items() if run_id is not None}


async def _runs_told_in_chat(
    db: AsyncSession, run: m.AgentRun, session_id: uuid.UUID
) -> set[uuid.UUID | None]:
    """The runs behind the chat's messages, and those pinned to a turn of it.
    Not those withheld from the model as whoever wrote the turn `run` answers
    may not see them, or not now (`chat.told`)."""
    from oc8.chat.told import turn_writer
    from oc8.data_rights.results import hidden_among

    in_chat = (
        m.ChatMessage.tenant_id == run.tenant_id,
        m.ChatMessage.session_id == session_id,
    )
    found: set[uuid.UUID | None] = set((await runs_behind(db, *in_chat)).values())
    for refs in await db.scalars(select(m.ChatMessage.context_refs).where(*in_chat)):
        for ref in refs if isinstance(refs, list) else []:
            if isinstance(ref, dict) and ref.get("kind") == "run":
                found.add(uuid_or_none(ref.get("id")))
    session = await db.get(m.ChatSession, session_id)
    if session is not None:
        writer = await turn_writer(db, run.context or {}, session=session)
        found -= await hidden_among(db, found, member_id=writer)
    return found


async def _runs_told_in_conversation(db: AsyncSession, run: m.AgentRun) -> set[uuid.UUID | None]:
    """The runs that wrote what `run` is shown of its messenger conversation
    (`agent.preamble`)."""
    from oc8.conversations.log import recent

    ref = (run.context or {}).get("conversation")
    if not isinstance(ref, dict) or (login_id := uuid_or_none(ref.get("login_id"))) is None:
        return set()
    rows = await recent(
        db,
        tenant_id=run.tenant_id,
        source=str(ref.get("source")),
        login_id=login_id,
        key=str(ref.get("key")),
    )
    return {row.run_id for row in rows}


async def flow_agent_runs(db: AsyncSession, flow_run: m.FlowRun) -> set[uuid.UUID | None]:
    """The agent runs whose results the flow run holds, every try of its items
    included."""
    items = runs_of_rows(
        m.AgentBatchRow.batch_id.in_(
            select(m.AgentBatch.id).where(m.AgentBatch.flow_run_id == flow_run.id)
        )
    )
    return set(
        await db.scalars(
            select(m.AgentRun.id).where(
                m.AgentRun.tenant_id == flow_run.tenant_id,
                m.AgentRun.id.in_(named_runs(flow_run.context or {})),
            )
        )
    ) | set(await db.scalars(select(items.c.run_id)))


async def flows_agent_runs(
    db: AsyncSession, flow_runs: Collection[m.FlowRun]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """`flow_agent_runs` by flow run, in one query. One that is gone may be named."""
    found = {flow_run.id: named_runs(flow_run.context or {}) for flow_run in flow_runs}
    if not found:
        return found
    of_these = one_of(m.AgentBatch.flow_run_id, found)
    items = runs_of_rows(m.AgentBatchRow.batch_id.in_(select(m.AgentBatch.id).where(of_these)))
    rows = await db.execute(
        select(m.AgentBatch.flow_run_id, items.c.run_id).join(
            items, items.c.batch_id == m.AgentBatch.id
        )
    )
    for flow_run_id, agent_run_id in rows:
        if agent_run_id is not None:
            found[flow_run_id].add(agent_run_id)
    return found


def named_runs(value: Any) -> set[uuid.UUID]:
    """Every `run_id` in the flow's stored stages and earlier rounds."""
    found: set[uuid.UUID] = set()
    if isinstance(value, Mapping):
        named = uuid_or_none(value.get("run_id"))
        found |= {named} if named is not None else set()
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found |= named_runs(item)
    return found


async def may_see_areas(
    db: AsyncSession, *, member_id: uuid.UUID | None, areas: Collection[str]
) -> bool:
    """Whether the member may see everything with these entries: their own, and
    the areas released to a department of theirs. Nobody sees another's own."""
    return set(areas) <= await seen_entries(db, member_id=member_id, entries=areas)


async def seen_entries(
    db: AsyncSession,
    *,
    member_id: uuid.UUID | None,
    entries: Collection[str],
    agent: m.Agent | None = None,
) -> frozenset[str]:
    """Those of `entries` the member may see: their own, what is released to a
    department of theirs, and with `agent` what they may learn through it. What
    somebody outside wrote in no system withholds nothing from anybody."""
    return (await _look(db, member_id=member_id, entries=entries, agent=agent)).seen


@dataclass(frozen=True)
class _Look:
    seen: frozenset[str]
    #: Looked up only where an entry needed them.
    tenant_id: uuid.UUID | None = None
    departments: frozenset[uuid.UUID] = frozenset()
    systems: Mapping[str, list[m.McpConnection]] = field(default_factory=dict)
    closed: frozenset[str] = frozenset()


async def _look(
    db: AsyncSession,
    *,
    member_id: uuid.UUID | None,
    entries: Collection[str],
    agent: m.Agent | None = None,
) -> _Look:
    outside = frozenset(entries) & _OF_NO_SYSTEM
    entries = of_systems(entries)
    member = await live_member(db, member_id) if member_id is not None and entries else None
    if member is None:
        return _Look(outside)
    departments: frozenset[uuid.UUID] | None = None
    systems: dict[str, list[m.McpConnection]] = {}
    released: dict[str, Released] = {}
    seen: set[str] = set()
    closed = await closed_entries(db, member.tenant_id, entries)
    for entry in set(entries):
        owner = member_of(entry)
        if owner is not None:
            if owner == member.id and entry not in closed:
                seen.add(entry)
            continue
        if departments is None:
            departments = await team_departments(db, member)
            systems = await systems_in_use(db, member.tenant_id)
            released = await released_by_name(
                db,
                tenant_id=member.tenant_id,
                names={conn.name for conns in systems.values() for conn in conns},
                departments=departments,
                agent=agent,
            )
        system, areas = area_of(entry)
        names = [conn.name for conn in systems.get(system, [])]
        if any(name in released and released[name].covers(areas) for name in names):
            seen.add(entry)
    return _Look(outside | seen, member.tenant_id, departments or frozenset(), systems, closed)


@dataclass(frozen=True)
class Sight:
    """What a member may see of what runs read: the entries that are theirs
    anywhere, and by agent those a release of that agent for the WHOLE system to
    a department of theirs adds, for what that agent read itself: they may ask
    it for everything there. A release for some areas adds nothing, nor does one
    for people from outside."""

    seen: frozenset[str]
    through: Mapping[uuid.UUID, frozenset[str]]
    #: What nobody sees just now, also not whoever it was read for (`closed_entries`).
    closed: frozenset[str] = frozenset()

    def shows(
        self, entries: Collection[str], readers: Collection[str], *, of: uuid.UUID | None = None
    ) -> bool:
        """Whether all of `entries` may be seen, `readers` (`READ_BY_KEY`) having
        read them. `of`: on a page of this agent's, where only what it alone
        read is added."""
        rest = set(entries) - self.seen
        if not rest:
            return True
        by: dict[str, set[uuid.UUID | None]] = {}
        for said in readers:
            agent_id, entry = reader_and_entry(said)
            by.setdefault(entry, set()).add(agent_id)
        return all(
            entry in by
            and (of is None or by[entry] == {of})
            and all(a is not None and entry in self.through.get(a, ()) for a in by[entry])
            for entry in rest
        )

    def shown_sql(
        self, stored: ColumnElement[Any], agent_id: ColumnElement[Any]
    ) -> list[ColumnElement[bool]]:
        """`shows` for a queried row with entries in `stored`, on a page of the
        agent `agent_id`: one of these holds."""
        alike: dict[frozenset[str], list[uuid.UUID]] = {}
        for agent, added in self.through.items():
            alike.setdefault(added, []).append(agent)
        return [holds_only(stored, self.seen)] + [
            and_(
                agent_id.in_(agents),
                holds_only(stored, self.seen | added),
                _read_by_alone(stored, agent_id, added),
            )
            for added, agents in alike.items()
        ]


def _read_by_alone(
    stored: ColumnElement[Any], agent_id: ColumnElement[Any], entries: Collection[str]
) -> ColumnElement[bool]:
    """Of `entries`, the queried row holds only what the agent alone read."""
    none = cast([], JSONB)
    held = func.coalesce(stored[AREAS_KEY], none)
    readers = func.coalesce(stored[READ_BY_KEY], none)
    agent = cast(agent_id, Text)
    each = func.jsonb_array_elements_text(readers).table_valued("said").render_derived()
    said = each.c.said
    by_another = (
        select(literal(1))
        .select_from(each)
        .where(
            func.substr(said, _AGENT_ID_LENGTH + 2).in_(sorted(entries)),
            func.left(said, _AGENT_ID_LENGTH) != agent,
        )
        .correlate_except(each)
    )
    has = [
        or_(
            not_(held.op("?", return_type=Boolean)(entry)),
            readers.op("?", return_type=Boolean)(func.concat(agent, " ", entry)),
        )
        for entry in sorted(entries)
    ]
    return and_(not_(by_another.exists()), *has)


async def sight(
    db: AsyncSession, *, member_id: uuid.UUID | None, entries: Collection[str]
) -> Sight:
    """What the member may see of `entries`: one query more than `seen_entries`,
    however many runs or agents there are."""
    look = await _look(db, member_id=member_id, entries=entries)
    named: dict[str, set[tuple[str, str]]] = {}
    for conns in look.systems.values():
        for conn in conns:
            named.setdefault(conn.name, set()).add(system_of(conn))
    #: By name a release goes by, never one that more than one system has.
    unseen: dict[str, set[str]] = {}
    for entry in filter(of_a_release, set(entries) - look.seen):
        for conn in look.systems.get(area_of(entry)[0], []):
            if len(named[conn.name]) == 1:
                unseen.setdefault(conn.name, set()).add(entry)
    if not unseen or not look.departments or look.tenant_id is None:
        return Sight(look.seen, {}, look.closed)
    through: dict[uuid.UUID, set[str]] = {}
    for agent_id, name in await agents_released_in_full(
        db, tenant_id=look.tenant_id, department_ids=look.departments, tool_keys=unseen
    ):
        through.setdefault(agent_id, set()).update(unseen[name])
    by_agent = {agent_id: frozenset(added) for agent_id, added in through.items()}
    return Sight(look.seen, by_agent, look.closed)


async def systems_in_use(
    db: AsyncSession, tenant_id: uuid.UUID
) -> dict[str, list[m.McpConnection]]:
    """The connections in use by system, one for each name a system has."""
    from oc8.connections.tool_connection import not_retired

    found: dict[str, dict[str, m.McpConnection]] = {}
    for conn in await db.scalars(
        select(m.McpConnection).where(m.McpConnection.tenant_id == tenant_id, not_retired())
    ):
        found.setdefault(system_key(conn), {}).setdefault(conn.name, conn)
    return {key: list(by_name.values()) for key, by_name in found.items()}
