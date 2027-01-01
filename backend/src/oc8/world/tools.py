"""The map as tools of agents and Oscar (`tool_schemas`): who is offered them, and how an
answer of the map is put to a model.

Every reader is called through `ask_map`, which marks the run before anything of the
answer is here. What an answer holds comes from systems and people: it is material for
the model, so it goes into a fence, each text on one line. Outside the fence stands only
what oc8 says itself.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, get_args

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.data_rights.private_work import holds_private_words
from oc8.data_rights.touched import system_in
from oc8.db.savepoints import contained
from oc8.modelrouter import ToolCall
from oc8.records.sources import (
    CITE_FIELD,
    MOST_PER_ANSWER,
    Source,
    give_numbers,
    how_to_cite,
    record_key,
)
from oc8.runtime.fencing import fence, one_line
from oc8.world import colleagues, notes, read, ways
from oc8.world.asking import AsAsked, Asked, ask_map
from oc8.world.calls import (
    MOST_CHARS,
    Refused,
    Told,
    ref_of,
    time_of,
    told_in,
    told_time,
    words_of,
    zone_of,
)
from oc8.world.contract import CoreKind, LinkKind
from oc8.world.looks import Fact
from oc8.world.own import sources as own_sources
from oc8.world.own import tools as own_tools
from oc8.world.own import whose
from oc8.world.read import Card, Line, Link, Links, Record, Thing
from oc8.world.sight import WorldSight, may_open_world, world_sight
from oc8.world.telling import NOTHING, as_json, clean, filled, shared_out_of
from oc8.world.tool_schemas import (
    COLLEAGUE_FIND,
    NO_NOTES,
    OWN_CHATS,
    OWN_FIND,
    OWN_TOOL_NAMES,
    WORLD_ASK,
    WORLD_CONNECT,
    WORLD_FIND,
    WORLD_LOOK,
    WORLD_NOTE,
    WORLD_TOOL_NAMES,
    WORLD_WATCH,
)
from oc8.world.watch import tools as watch_tools
from oc8.world.watch.whom import sight_of_run

if TYPE_CHECKING:
    from oc8.agent.harness.stages.b_direct_access import DirectAccessView
    from oc8.data_rights.asker import Asker

logger = logging.getLogger(__name__)

#: Of one that was asked for some kinds of linked records. A longer one becomes a file
#: (`c_spill.SPILL_THRESHOLD_CHARS`).
MOST_CHARS_OF_KINDS: Final = 7_800
#: What is asked of the map: more than has room.
_MOST_HITS: Final = 25
_MOST_LINES: Final = 30
#: The most characters of the facts of one record.
_MOST_FACTS: Final = 1200
#: How much of the room each part of a thing has for sure.
_SHARES: Final = {"records": 0.36, "queries": 0.1, "notes": 0.16, "links": 0.22, "history": 0.14}
#: The most characters of one note: a longer one ends in "…".
_MOST_NOTE: Final = 500


# ------------------------------------------------------------------ who is offered them


async def world_tools_for(
    db: AsyncSession, *, run: m.AgentRun | None, agent: m.Agent, asker: Asker | None = None
) -> frozenset[str]:
    """The tools `run` is offered: none where they could never answer. `asker`: when the
    caller knows it."""
    if run is None:
        return frozenset()
    if asker is None:
        asker = await _asker_of(db, run)
    return (
        await _of_the_map(db, run, agent, asker)
        | await _of_ones_own(db, run, agent, asker)
        | await _of_old_chats(db, run, agent, asker)
        | await _of_watches(db, run, agent, asker)
        | await _of_colleagues(db, run)
    )


async def _of_colleagues(db: AsyncSession, run: m.AgentRun) -> frozenset[str]:
    if await colleagues.who_asks(db, run) is None:
        return frozenset()
    return frozenset({COLLEAGUE_FIND.name})


async def _of_ones_own(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker
) -> frozenset[str]:
    """That for what is the asker's own: nothing to do with the map or a right to it."""
    member_id = await whose.whose_own(db, run, agent, asker)
    if member_id is None:
        return frozenset()
    has_any = await own_sources.has_any(db, tenant_id=run.tenant_id, member_id=member_id)
    return OWN_TOOL_NAMES if has_any else frozenset()


async def _of_old_chats(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker
) -> frozenset[str]:
    """That for the asker's own conversations with Oscar: nothing to do with the map."""
    from oc8.copilot import old_chats  # it reaches modules that import the map

    member_id = await whose.whose_own(db, run, agent, asker)
    if member_id is None:
        return frozenset()
    asking = await old_chats.asking_for(db, run, agent, member_id)
    return frozenset({OWN_CHATS.name}) if await old_chats.has_chats(db, asking) else frozenset()


async def _of_watches(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker
) -> frozenset[str]:
    """What the asker watches is theirs alone, and it is of the map: both have to hold."""
    member_id = await whose.whose_own(db, run, agent, asker)
    if member_id is None or not await ways.has_systems(db, run.tenant_id):
        return frozenset()
    may = await may_open_world(db, run, member_id)
    return frozenset({WORLD_WATCH.name}) if may else frozenset()


async def _of_the_map(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker
) -> frozenset[str]:
    if not await ways.has_systems(db, run.tenant_id):
        return frozenset()
    if asker.kind == "automatic":
        sees = await sight_of_run(db, run, agent, asker)
        sight = await world_sight(db, asker=sees, agent=agent, own_login=False)
        if not any(sight.kinds.values()):
            return frozenset()
    tools = await _open_to(db, run, asker)
    if WORLD_NOTE.name in tools and await holds_private_words(db, run):
        tools -= {WORLD_NOTE.name}
    return tools


async def _open_to(db: AsyncSession, run: m.AgentRun, asker: Asker) -> frozenset[str]:
    """The tools whoever `run` asks for may use. What they answer, `world_sight` decides,
    and whether the run may leave a note, `holds_private_words`."""
    if asker.kind == "automatic":
        return WORLD_TOOL_NAMES
    # An area released to people outside is for what an agent tells them, not for them to
    # search. Who is not known may be one of them.
    if asker.kind != "person" or asker.member_id is None:
        return frozenset()
    return WORLD_TOOL_NAMES if await may_open_world(db, run, asker.member_id) else frozenset()


async def _asker_of(db: AsyncSession, run: m.AgentRun) -> Asker:
    from oc8.data_rights.asker import resolve_asker  # it reaches modules that import the map

    return await resolve_asker(db, run)


# -------------------------------------------------------------------- what is answered


async def execute_world_tool(
    db: AsyncSession,
    *,
    run: m.AgentRun | None,
    agent: m.Agent,
    tc: ToolCall,
    originating_operator: str | None = None,
    cards: list[dict[str, Any]] | None = None,
) -> str:
    """The answer to a call. In a request it ends the transaction of `db` (`ask_map`).
    `cards` gets what the person is shown with it."""
    if run is None or not await _may_call(db, run, agent, tc.name):
        if tc.name == COLLEAGUE_FIND.name:
            # As where nobody was found: it would tell that there is a directory.
            return NOTHING
        return f"ERROR: {tc.name} is not available in this run"
    # Asked again: what the run was told since it was offered the tool may be private.
    if tc.name == WORLD_NOTE.name and await holds_private_words(db, run):
        return f"ERROR: {NO_NOTES}"
    about = _ABOUT.get(tc.name, "the company overview")
    # The person's own clock where Oscar answers them; any other agent is told in UTC.
    zone = await zone_of(db, run) if agent.is_tenant_assistant else None
    try:
        with told_in(zone):
            asked = await _CALLS[tc.name](db, run, agent, tc.arguments)
    except Refused as exc:
        return f"ERROR: {exc}"
    except Exception as exc:
        # By its class only: a text of the database may quote a record.
        logger.warning("%s failed: %s", tc.name, type(exc).__name__)
        return f"ERROR: {about} could not be read. That says nothing of what is there."
    if asked.busy_for is not None:
        return (
            f"{about[0].upper()}{about[1:]} is busy and was not looked up, which says nothing of "
            f"what is there. Try again in {asked.busy_for} seconds."
        )
    told = asked.answer or Told(asked.made_from)
    told = replace(told, parts=_citable(told.parts))
    kept = _written(asked, told)
    entries = [entry for some in kept.values() for entry in some]
    # Before the numbers, which hold the run's row: a system's answer does it in this order.
    await _remember(db, run, [entry["oc8_url"] for entry in entries if entry.get("oc8_url")])
    text = _text(asked, told, await _numbered(db, run, kept))
    noted = tc.name == WORLD_NOTE.name and entries
    action = "world.noted" if noted else "world.read"
    await _note(db, run, agent, action, originating_operator)
    if told.card is not None and cards is not None:
        cards.append(told.card)
    return text


async def _may_call(db: AsyncSession, run: m.AgentRun, agent: m.Agent, name: str) -> bool:
    if name == COLLEAGUE_FIND.name:
        return name in await _of_colleagues(db, run)
    asker = await _asker_of(db, run)
    if name in OWN_TOOL_NAMES:
        return name in await _of_ones_own(db, run, agent, asker)
    if name == OWN_CHATS.name:
        return name in await _of_old_chats(db, run, agent, asker)
    if name == WORLD_WATCH.name:
        return name in await _of_watches(db, run, agent, asker)
    return name in await _open_to(db, run, asker)


async def _remember(db: AsyncSession, run: m.AgentRun, urls: Sequence[str]) -> None:
    """Else the check of the final answer takes the links out (`records.vetting`)."""
    from oc8.records.registry import link_scope, remember_links

    if not urls:
        return
    try:
        scope = await link_scope(db, run=run)
        async with db.begin_nested():
            await remember_links(db, tenant_id=run.tenant_id, scope=scope, urls=urls)
    except Exception as exc:
        logger.warning("links of the map could not be remembered: %s", type(exc).__name__)


async def _note(
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    action: str,
    originating_operator: str | None,
) -> None:
    from oc8.audit.tool_calls import run_link

    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="agent",
        actor_id=agent.id,
        category="tool_action",
        action=action,
        # Neither what it was about nor how much there was: whoever reads the audit may
        # not see it.
        resource=run_link(run.id, run.context),
        decision="allow",
        originating_operator=originating_operator,
    )


# --------------------------------------------------------------------------- the calls


async def _find(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    text, kinds = words_of(arguments.get("text")), await _kinds(arguments.get("kinds"))
    since = time_of(arguments.get("changed_since"), "changed_since", await zone_of(db, run))

    async def hits(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told:
        found = await read.search(db, sight, text, kinds=kinds, limit=_MOST_HITS)
        at = await _places(db, sight, [hit.record for hit in found.hits])
        entries = [
            _entry(hit.record, at)
            | filled(also_in=[clean(name) for name in hit.systems if name != hit.record.system])
            for hit in found.hits
        ]
        notes = []
        if since is not None:
            notes = ["changed_since was not used: world_look has a thing's history."]
        return Told(found.made_from, parts={"hits": entries}, more=found.more, notes=notes)

    async def changes(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told:
        assert since is not None
        found = await read.changes(db, sight, since, kinds=kinds, limit=_MOST_LINES)
        at = await _places(db, sight, [line.record for line in found.lines])
        entries = [_happened(line, at) for line in found.lines]
        return Told(found.made_from, parts={"changes": entries}, more=found.more)

    async def systems(db: AsyncSession, _: WorldSight, who: AsAsked) -> Told:
        found = await ways.system_map(db, **who)
        entries = [
            filled(
                system=clean(entry.system),
                holds_kinds=entry.holds_kinds,
                holds_areas=entry.holds_areas,
                by_own_login=entry.by_own_login or None,
            )
            | {"searchable_here": entry.on_map}
            for entry in found.systems
        ]
        notes = ["A system that is not listed may exist all the same."]
        if not all(entry.on_map for entry in found.systems):
            notes.append(
                "Where `searchable_here` is empty, these tools look nothing up: use the "
                "system's own."
            )
        if kinds:
            notes.append("`kinds` was not used: it needs `text` or `changed_since`.")
        return Told(
            found.made_from,
            parts={"systems": entries},
            notes=notes,
            by_own_login=found.by_own_login,
        )

    if text:
        return await ask_map(db, run, agent, hits)
    return await ask_map(db, run, agent, changes if since is not None else systems)


async def _look(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    ref_id, kinds = ref_of(arguments, "ref"), await _kinds(arguments.get("kinds"))
    if kinds:
        return await _look_for(db, run, agent, ref_id, kinds)
    grant = await _grant(db, run, agent)

    async def thing(db: AsyncSession, sight: WorldSight, who: AsAsked) -> Told | None:
        found = await read.view(db, sight, ref_id)
        if found is None:
            return None
        on_offer = await ways.offered(db, **who, grant=grant, ref_id=ref_id)
        # Wide on purpose: that a query is on offer tells which areas are open.
        made_from = found.made_from | on_offer.made_from
        silent = [*found.silent, *on_offer.silent]
        queries = []
        if isinstance(on_offer, ways.Offered):
            queries = [
                {"query": one.key, "label": clean(one.label), "finds": one.kind}
                for one in on_offer.queries
            ]
        linked = _by_urgency(found.links)
        about = [
            *found.records,
            *(one.record for one in linked),
            *(line.record for line in found.history),
        ]
        at = await _places(db, sight, about)
        said = _unread(found)
        if found.notes:
            said.append("Notes are the words of people and agents, no facts of a system.")
        if agent.is_tenant_assistant and not grant.reached:
            said.append("No queries: the person has let you use no system in this conversation.")
        return Told(
            made_from,
            head=filled(name=clean(found.name), kind=found.kind, roles=found.roles),
            parts={
                "records": [_record(one, at) for one in found.records],
                "queries": queries,
                "notes": [_noted(one) for one in found.notes],
                "links": _links(linked, at),
                "history": [_happened(line, at) for line in found.history],
            },
            more=bool(found.more_of) or found.more_history or found.more_notes,
            rest=lambda kinds: _rest_of({*kinds, *found.more_of}, queries),
            notes=said,
            silent=silent,
        )

    return await ask_map(db, run, agent, thing)


async def _look_for(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, ref_id: uuid.UUID, kinds: Collection[str]
) -> Asked[Told | None]:
    """The linked records of these kinds alone, which so have all the room."""

    async def some(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
        found = await read.links(db, sight, ref_id, kinds, most=read.MOST_OF_A_KIND)
        if found is None:
            return None
        linked = _by_urgency(found.links)
        at = await _places(db, sight, [one.record for one in linked])
        there = {*found.more_of, *(one.record.kind for one in linked)}
        none = sorted(set(kinds) - there)
        said = [f"Linked to it you may see none of: {', '.join(none)}."] if none else []
        return Told(
            # As wide as the whole look: what is missing tells of the areas too.
            found.made_from | read.everything(sight),
            head=filled(name=clean(found.of.name), kind=found.of.kind),
            parts={"links": _links(linked, at)},
            more=bool(found.more_of),
            rest=lambda _: (
                "The rest is in the system itself, or in a world_ask query if it has one."
            ),
            notes=[*_unread(found), *said],
            silent=found.silent,
            room=MOST_CHARS_OF_KINDS,
        )

    return await ask_map(db, run, agent, some)


def _links(linked: Iterable[Link], at: Mapping[uuid.UUID, ways.Pointer]) -> list[dict[str, Any]]:
    return [{"link": _way(one.kind, one.outward, "it")} | _entry(one.record, at) for one in linked]


def _unread(found: Thing | Links) -> list[str]:
    more = ", ".join(found.more_of)
    return [f"More may be linked than were read: {more}."] if more else []


def _by_urgency(links: Iterable[Link]) -> list[Link]:
    return _in_turn(sorted(links, key=lambda one: _urgency(one.record)))


def _urgency(card: Card) -> tuple[bool, bool, dt.date, float]:
    """What is open comes first, of that what has been due longest, then the newest."""
    return not card.is_open, card.due_on is None, card.due_on or dt.date.max, -_seconds(card)


def _in_turn(links: Iterable[Link]) -> list[Link]:
    """One of each kind, then the next: what is cut off is no whole kind."""
    seen: Counter[str] = Counter()
    turns = []
    for one in links:
        turns.append((seen[one.record.kind], one))
        seen[one.record.kind] += 1
    return [one for _, one in sorted(turns, key=lambda turn: turn[0])]


def _rest_of(kinds: Collection[str], queries: Sequence[Mapping[str, Any]]) -> str:
    """What gets more of a thing."""
    if not kinds:
        return "More of the history is in its systems. More of the notes these tools do not give."
    ways_on = [f'"{one["query"]}"' for one in queries if one["finds"] in kinds]
    look = f"world_look with `kinds` {' or '.join(as_json([kind]) for kind in sorted(kinds))}"
    if ways_on:
        return f"For the rest: world_ask with the query {' or '.join(ways_on)}, or {look}."
    return f"For the rest: {look}."


async def _connect(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    a, b = ref_of(arguments, "a"), ref_of(arguments, "b")

    async def way(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
        found = await read.path(db, sight, a, b)
        if found is None:
            return None
        at = await _places(db, sight, [step.record for step in found.steps])
        steps = [
            filled(
                link=_way(step.link, bool(step.outward), "the one before") if step.link else None
            )
            | _entry(step.record, at)
            for step in found.steps
        ]
        return Told(found.made_from, parts={"way": steps})

    return await ask_map(db, run, agent, way)


async def _ask(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    ref_id, key = ref_of(arguments, "ref"), words_of(arguments.get("query"))
    if not key:
        raise Refused("world_ask needs the `query` that world_look names")
    grant = await _grant(db, run, agent)
    if agent.is_tenant_assistant and not grant.reached:
        # Before anything is counted or looked up, so that it says nothing of the record.
        raise Refused(
            "no query can be sent, as the person has let you use no system in this "
            "conversation. If you have offer_direct_access, it asks them"
        )

    async def query(_: AsyncSession, sight: WorldSight, who: AsAsked) -> Told:
        found = await ways.run_query(sight.tenant_id, **who, grant=grant, ref_id=ref_id, key=key)
        if isinstance(found, ways.Nothing):
            notes = ["Or it is no query on offer to you: world_look lists those."]
            return Told(found.made_from, notes=notes, silent=found.silent)
        notes = []
        if found.problem is not None:
            notes = [f"No answer ({found.problem}): it is not known whether there are records."]
        elif not found.records:
            notes = ["The system found no record for this query."]
        if found.capped:
            notes.append("Not all addresses and people of the company were asked about.")
        return Told(
            found.made_from,
            head=filled(
                query=key,
                system=clean(found.system),
                kind=found.kind,
                asked_at=told_time(dt.datetime.now(dt.UTC)),
            ),
            parts={
                "records": [
                    _live(one, row, found)
                    for one, row in zip(found.records, found.rows, strict=True)
                ]
            },
            more=found.more,
            rest=lambda _: "This query gives no more of them: the rest is in the system itself.",
            notes=notes,
            silent=[*found.silent, *([found.system] if found.problem is not None else [])],
            by_own_login=found.by_own_login,
        )

    return await ask_map(db, run, agent, query, query=True)


async def _write_note(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    ref_id = ref_of(arguments, "ref")
    try:
        words = notes.cleaned(arguments.get("text"))
    except ValueError as exc:
        raise Refused(f"`text` {exc}") from None
    no_more = Refused(f"this run has written its {notes.PER_RUN} notes")
    if await notes.full(db, run) and not await notes.has_written(db, run, words):
        # Before anything is looked up, so that it says nothing of the record.
        raise no_more

    async def there(db: AsyncSession, sight: WorldSight, _: AsAsked) -> read.Spot | None:
        return await read.spot(db, sight, ref_id)

    asked = await ask_map(db, run, agent, there)
    told = None
    if (at := asked.answer) is not None:
        # After the run was marked with the look: the note carries that too.
        try:
            written = await notes.write_for_run(db, at.name, words, run=run)
        except notes.PrivateWords:
            raise Refused(NO_NOTES) from None
        if not written:
            raise no_more
        told = Told(
            at.made_from,
            parts={"noted": [filled(ref=str(ref_id), kind=at.card.kind, name=clean(at.card.name))]},
            notes=["Noted. It is read by those who may see the record and all this run has read."],
        )
    return Asked(told, asked.made_from, asked.silent, asked.by_own_login, asked.busy_for)


async def _find_own(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    with_map = WORLD_FIND.name in await _open_to(db, run, await _asker_of(db, run))
    return await own_tools.find(db, run, agent, arguments, with_map=with_map)


async def _old_chats(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, arguments: Mapping[str, Any]
) -> Asked[Told | None]:
    from oc8.copilot import old_chats

    return await old_chats.answer(db, run, agent, arguments)


_Call = Callable[
    [AsyncSession, m.AgentRun, m.Agent, Mapping[str, Any]], Awaitable[Asked[Told | None]]
]
_CALLS: Final[Mapping[str, _Call]] = {
    WORLD_FIND.name: _find,
    WORLD_LOOK.name: _look,
    WORLD_CONNECT.name: _connect,
    WORLD_ASK.name: _ask,
    WORLD_NOTE.name: _write_note,
    OWN_FIND.name: _find_own,
    OWN_CHATS.name: _old_chats,
    WORLD_WATCH.name: watch_tools.answer,
    COLLEAGUE_FIND.name: colleagues.find,
}
#: What could not be read, or is busy. Else the company overview.
_ABOUT: Final[Mapping[str, str]] = {
    OWN_FIND.name: "what is the person's own",
    OWN_CHATS.name: "the list of earlier conversations",
    COLLEAGUE_FIND.name: "the directory of colleagues",
}


async def _grant(db: AsyncSession, run: m.AgentRun, agent: m.Agent) -> DirectAccessView:
    """Without what would ask the person first: the map raises no card."""
    from oc8.connections.direct_access import load_direct_access

    view = await load_direct_access(db, run=run, agent=agent)
    silent = {key: lent for key, lent in view.granted.items() if key not in view.asks}
    return replace(view, granted=silent)


# ------------------------------------------------------------------------ what is asked


async def _kinds(raw: Any) -> list[str]:
    """The kinds that are asked for, also said as "Orders" or all in one string."""
    some = raw if isinstance(raw, list) else [raw]
    words = [word for one in some[:20] for word in re.findall(r"\w+", words_of(one).lower())]
    core = frozenset(get_args(CoreKind))
    if None not in (kinds := [_kind(word, core) for word in words]):
        return [kind for kind in kinds if kind]
    known = core | await asyncio.to_thread(ways.declared_kinds)
    if None in (kinds := [_kind(word, known) for word in words]):
        # Without those of the capas: they would tell of the systems.
        raise Refused(f"`kinds` takes only these: {', '.join(get_args(CoreKind))}")
    return [kind for kind in kinds if kind]


def _kind(word: str, known: Collection[str]) -> str | None:
    forms = word, word.removesuffix("s"), word.removesuffix("ies") + "y"
    return next((form for form in forms if form in known), None)


# --------------------------------------------------------- a record, as the model reads it


async def _places(
    db: AsyncSession, sight: WorldSight, cards: Iterable[Card]
) -> dict[uuid.UUID, ways.Pointer]:
    """Where the records of an answer are. Asks no system again."""
    return await ways.pointers(db, sight, {card.ref_id for card in cards})


def _where(card: Card, at: Mapping[uuid.UUID, ways.Pointer]) -> dict[str, Any]:
    found = at.get(card.ref_id)
    return filled(
        ref=str(card.ref_id),
        kind=card.kind,
        name=clean(card.name),
        system=clean(card.system),
        record=clean(found.record_id) if found else None,
        oc8_url=found.url if found else None,
        **{CITE_FIELD: _source(card, found) if found else None},
    )


def _source(card: Card, at: ways.Pointer) -> Source:
    name = clean(card.name)
    return Source(
        record_key(system_in(at.mark), at.place, at.entity, at.record_id),
        name or f"{card.kind} #{clean(at.record_id)}",
        at.url or "",
        clean(card.system),
        frozenset({at.mark}),
        bool(name),
    )


def _entry(card: Card, at: Mapping[uuid.UUID, ways.Pointer]) -> dict[str, Any]:
    return _where(card, at) | filled(
        status=clean(card.status),
        open=card.is_open,
        archived=card.archived or None,
        due=clean(card.due_on),
        changed=told_time(card.changed_at),
    )


def _record(one: Record, at: Mapping[uuid.UUID, ways.Pointer]) -> dict[str, Any]:
    found = at.get(one.ref_id)
    return _entry(one, at) | filled(
        created=told_time(one.created_at) if one.created_at else None,
        facts=_within({fact.label: _told(fact) for fact in one.facts}, _MOST_FACTS),
        read_with={"tool": found.tool, "arguments": found.arguments}
        if found and found.tool
        else None,
    )


def _told(fact: Fact) -> Any:
    if fact.value_label is not None:
        return fact.value_label
    return f"{fact.value} {fact.currency}" if fact.currency else fact.value


def _live(record: Mapping[str, Any], row: ways.Row, found: ways.QueryResult) -> dict[str, Any]:
    """A record of a query, as the system has it now."""
    name = clean(record["name"]) if isinstance(record.get("name"), str) else ""
    source = Source(
        record_key(system_in(found.mark), found.place, found.entity, row.record),
        name or f"{found.kind} #{clean(row.record)}",
        row.url or "",
        clean(found.system),
        frozenset({found.mark}),
        bool(name),
    )
    own = filled(record=clean(row.record), oc8_url=row.url, **{CITE_FIELD: source})
    fields = {one.label: _told(cell) for one, cell in zip(found.columns, row.cells, strict=True)}
    # The system may have a field named like oc8's own.
    return own | _within({k: v for k, v in fields.items() if k not in own}, _MOST_FACTS)


def _happened(line: Line, at: Mapping[uuid.UUID, ways.Pointer]) -> dict[str, Any]:
    by = clean(line.agent) or "an agent" if line.by_agent else None
    return filled(
        at=told_time(line.at),
        what=line.what,
        field=clean(line.field),
        old=clean(line.old),
        new=clean(line.new),
        by_agent=by,
        person=clean(line.person),
        reason=clean(line.reason),
        outcome=clean(line.outcome),
    ) | _where(line.record, at)


def _noted(one: read.Note) -> dict[str, Any]:
    return filled(
        note=one_line(one.text, _MOST_NOTE),
        at=told_time(one.at),
        by_agent=clean(one.agent) or "an agent" if one.by_agent else None,
        by_person=None if one.by_agent else clean(one.person) or "a person",
        shared_out_of=shared_out_of(one.shared_from),
    )


def _way(kind: LinkKind, outward: bool, other: str) -> str:
    return f"{other} {kind} this" if outward else f"this {kind} {other}"


def _within(fields: Mapping[str, Any], most: int) -> dict[str, Any]:
    """The first of `fields` that have room."""
    kept: dict[str, Any] = {}
    for name, value in fields.items():
        if value is None:
            continue
        one = {one_line(str(name), 60): clean(value)}
        if len(as_json(kept | one)) > most:
            return kept | {"more_fields": True}
        kept |= one
    return kept


def _seconds(card: Card) -> float:
    return card.changed_at.timestamp()


# -------------------------------------------------------------------------- the answer


_Parts = Mapping[str, Sequence[Mapping[str, Any]]]


async def _numbered(db: AsyncSession, run: m.AgentRun, kept: _Parts) -> _Parts:
    """The first records with the numbers they are cited by: only what is told gets one."""
    sources = [entry[CITE_FIELD] for some in kept.values() for entry in some if CITE_FIELD in entry]
    numbers: Mapping[str, int] = {}
    try:
        async with contained(db):
            numbers = await give_numbers(db, run, sources)
    except Exception as exc:
        logger.warning("records of the map got no numbers: %s", type(exc).__name__)
    return _cited(kept, {key: f"[{n}]" for key, n in numbers.items()})


def _citable(parts: _Parts) -> _Parts:
    """Only the first records with what makes them citable."""
    found = [entry[CITE_FIELD] for some in parts.values() for entry in some if CITE_FIELD in entry]
    keys = list(dict.fromkeys(source.key for source in found))[:MOST_PER_ANSWER]
    return _cited(parts, {source.key: source for source in found if source.key in keys})


def _cited(parts: _Parts, by_key: Mapping[str, Any]) -> _Parts:
    """Each entry cited as `by_key` has it, or not at all."""
    return {
        part: [
            {
                name: by_key[value.key] if name == CITE_FIELD else value
                for name, value in entry.items()
                if name != CITE_FIELD or value.key in by_key
            }
            for entry in some
        ]
        for part, some in parts.items()
    }


def _written(asked: Asked[Told | None], told: Told) -> _Parts:
    """The entries that have room in the text."""
    room = told.room
    while True:
        kept = _fitting(told.parts, room)
        size = len(_text(asked, told, kept))
        if size <= told.room or not any(kept.values()):
            return kept
        room -= size - told.room


def _fitting(parts: _Parts, room: int) -> dict[str, Sequence[Mapping[str, Any]]]:
    """The first entries of each part: as many as its share has room for, and then what
    the others left free."""
    sizes = {name: [len(as_json(entry)) + 2 for entry in some] for name, some in parts.items()}
    count = dict.fromkeys(parts, 0)
    free = room
    for shares in (_SHARES, {}):
        for name, of in sizes.items():
            left = min(free, int(room * shares.get(name, 1)))
            while count[name] < len(of) and of[count[name]] <= left:
                left -= of[count[name]]
                free -= of[count[name]]
                count[name] += 1
    return {name: some[: count[name]] for name, some in parts.items()}


def _text(asked: Asked[Told | None], told: Told, kept: _Parts) -> str:
    left_out = {
        name: all_[len(kept[name]) :]
        for name, all_ in told.parts.items()
        if len(all_) > len(kept[name])
    }
    lines = []
    if not told.head and not any(told.parts.values()):
        lines.append(NOTHING)
    chunks = []
    if asked.silent:
        # In the fence: whoever connected a system has named it.
        chunks = [
            f'"missing_systems":{as_json([one_line(name, 60) for name in asked.silent[:20]])}'
        ]
        lines.append(
            "The missing_systems did not answer, so what they hold is not in here and may "
            "exist all the same. Say so."
        )
    if told.more or left_out:
        kinds = {entry["kind"] for entry in left_out.get("links", ())}
        lines.append(f"there_may_be_more: true. {told.rest(kinds)}")
    if left_out:
        counts = "; ".join(_counted(name, some) for name, some in left_out.items())
        lines.append(f"Read, but left out here for length: {counts}.")
    lines += told.notes
    if asked.by_own_login:
        lines.append("Of some systems only what the person's own login opens is shown.")
    cited = [entry[CITE_FIELD] for some in kept.values() for entry in some if CITE_FIELD in entry]
    if cited:
        lines.append(how_to_cite(str(cited[0])))
    chunks += [f"{as_json(name)}:{as_json(value)}" for name, value in told.head.items()]
    for name, some in kept.items():
        if some:
            chunks.append(f"{as_json(name)}:[\n" + ",\n".join(map(as_json, some)) + "\n]")
    if chunks:
        lines.append(fence("{" + ",\n".join(chunks) + "}", tag="tool_output"))
    return "\n".join(lines)


def _counted(name: str, left_out: Sequence[Mapping[str, Any]]) -> str:
    if name != "links":
        return f"{len(left_out)} {name}"
    of = Counter(str(entry["kind"]) for entry in left_out)
    return "links to " + ", ".join(f"{count} {kind}" for kind, count in sorted(of.items()))


__all__ = ["MOST_CHARS", "MOST_CHARS_OF_KINDS", "execute_world_tool", "world_tools_for"]
