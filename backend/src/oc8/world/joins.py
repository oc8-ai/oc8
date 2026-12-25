"""Which references are the same company or person, and what people said of it.

First the links of a system count: an address and an employee are no thing of their
own there (`translate`), a daughter company is another one than its parent, and two
records of one system are never joined by themselves. Only then are the keys
compared across systems.

A pair is `sure` or `confirmed`, and joined, or `likely`, a suggestion. `sure` is
only a key that one record per system has: a second one, which may come later,
makes it a suggestion again. A wrong join would show one customer's matters under
another, so an automatic one also yields where it would bring together what a
person or a system keeps apart.

`group_id` is the smallest id among the references that are one thing. Always
computed from what is stored now, for everything that hangs together with the
references that changed: the order in which they came makes no difference.

Whatever writes references or corrections holds the organisation's map (`hold`),
always before its sources (`sources`) and their references: two passes at once
would each miss what the other brings.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from itertools import combinations, product
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlsplit

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.db.base import uuid7
from oc8.guardrails.addresses import base_address, is_free_mail, normalised_address

if TYPE_CHECKING:
    from oc8.auth import Principal

#: The strongest first.
_RULES: Final = ("vat", "mail", "domain")
#: `WorldJoin.rule` of what a person said.
BY_PERSON: Final = "person"

#: A key on more records than this in one system says nothing of those among
#: themselves; one that would make more pairs than this between systems, nothing
#: at all.
MOST_ALIKE: Final = 10
MOST_PAIRS: Final = 1000
#: The most changed references whose surroundings are looked at together.
_AT_ONCE: Final = 1000

#: Words of a mailbox that several people read, or a machine. Rather one too many:
#: it costs a join, not a wrong one.
_SHARED: Final = frozenset(
    """
    abuse accounting accounts admin administration alle anfrage anfragen ap ar auftrag
    auftraege bestellung bestellungen bewerbung billing booking buchhaltung buchung buero
    career careers company contact customerservice datenschutz dispo dispatch edv einkauf
    empfang enquiries enquiry export faktura feedback finance finanzen firma geschaeftsfuehrung
    geschaeftsleitung hallo hello help helpdesk hilfe hostmaster hr import info information
    inquiry invoice invoices it jobs kanzlei karriere kontakt kundendienst kundenservice lager
    legal logistik mail mailbox marketing newsletter noreply office order orders
    personal post postmaster praxis presse press privacy purchasing rechnung rechnungen
    reception reply reservierung root sales sekretariat service shop support team technik
    verkauf versand vertrieb verwaltung webmaster welcome zentrale
    """.split()
)


def normalise(rule: str, value: str) -> str | None:
    """One spelling for the same value; None for one that tells nobody apart."""
    if rule == "vat":
        found = re.sub(r"[\W_]", "", value).upper()
        digits = re.sub(r"\D", "", found)
        # "none", "0", "DE999999999": written where a number had to be.
        filler = not digits.strip("0") or (len(digits) > 2 and len(set(digits)) == 1)
        return None if filler else found
    if rule == "mail":
        return normalised_address(value)
    if rule == "domain":
        value = value.strip().lower()
        try:
            host = urlsplit(value if "://" in value else f"//{value}").hostname or ""
        except ValueError:
            return None
        host = host.removeprefix("www.").rstrip(".")
        return host if "." in host and not is_free_mail(host) else None
    return None


def _stands_for_the_company(address: str) -> bool:
    local = base_address(address).partition("@")[0]
    return any(word.strip("0123456789") in _SHARED for word in re.split(r"[^a-z0-9]+", local))


def _may_be_the_company(address: str) -> bool:
    """`meier@meier.example`: the firm, or the one of that name."""
    local, _, domain = base_address(address).partition("@")
    return local == domain.partition(".")[0]


# ------------------------------------------------------------------ what is stored


_Pair = tuple[uuid.UUID, uuid.UUID]
#: A record as a correction names it.
_Name = tuple[str, str, str, str]


@dataclass(frozen=True)
class _Ref:
    id: uuid.UUID
    system: str
    #: `WorldSource.target`: several sources may read one place.
    place: str
    record: tuple[str, str]
    kind: str
    group: uuid.UUID | None
    #: It names no company it belongs to.
    main: bool

    @property
    def name(self) -> _Name:
        return self.system, self.place, *self.record


@dataclass(frozen=True)
class _Join:
    rule: str
    certainty: Literal["sure", "likely", "confirmed"]

    @property
    def strength(self) -> tuple[bool, int]:
        return self.certainty == "sure", -_RULES.index(self.rule)


#: From a correction's side to the references of the other one. `OFFSET 0`: looked up
#: record by record, whatever is known of the tables' sizes while they fill.
_SAID: Final = """
    SELECT other.id
    FROM (
        SELECT ref.tenant_id, ref.entity, ref.record_id, source.system_key, source.target
        FROM world_ref ref JOIN world_source source ON source.id = ref.source_id
        WHERE ref.id = reach.id OFFSET 0
    ) AS own
    CROSS JOIN LATERAL (
        SELECT * FROM world_correction
        WHERE tenant_id = own.tenant_id AND verdict = 'same'
            AND {a}_system_key = own.system_key AND {a}_target = own.target
            AND {a}_entity = own.entity AND {a}_record_id = own.record_id
        OFFSET 0
    ) AS said
    JOIN world_source there ON there.tenant_id = said.tenant_id
        AND there.system_key = said.{b}_system_key AND there.target = said.{b}_target
    JOIN world_ref other ON other.source_id = there.id
        AND other.entity = said.{b}_entity AND other.record_id = said.{b}_record_id
"""

#: Everything whose joins or group the given references may bear on: what shares a
#: key or a join with one, and from there on whatever may be one thing with it. A
#: key on more records than there are sources is on two of one system: it joins
#: nothing, and nothing is followed through it.
_REACH: Final = text(f"""
    WITH RECURSIVE near (id) AS (
        SELECT id FROM world_ref WHERE id = ANY (CAST(:ids AS uuid[]))
        UNION SELECT ref_b_id FROM world_join WHERE ref_a_id = ANY (CAST(:ids AS uuid[]))
        UNION SELECT ref_a_id FROM world_join WHERE ref_b_id = ANY (CAST(:ids AS uuid[]))
        UNION SELECT other.ref_id FROM world_key own
        JOIN world_key other ON other.tenant_id = own.tenant_id
            AND other.rule = own.rule AND other.value = own.value
        WHERE own.ref_id = ANY (CAST(:ids AS uuid[]))
    ), reach (id) AS (
        SELECT id FROM near
        UNION
        SELECT next.id FROM reach CROSS JOIN LATERAL (
            {_SAID.format(a="a", b="b")}
            UNION ALL
            {_SAID.format(a="b", b="a")}
            UNION ALL
            SELECT other.ref_id
            FROM world_key own
            JOIN world_key other ON other.tenant_id = own.tenant_id
                AND other.rule = own.rule AND other.value = own.value
            WHERE own.ref_id = reach.id AND own.rule <> 'domain' AND (
                SELECT count(*) FROM (
                    SELECT 1 FROM world_key same
                    WHERE same.tenant_id = own.tenant_id
                        AND same.rule = own.rule AND same.value = own.value
                    LIMIT (SELECT count(*) + 1 FROM world_source WHERE tenant_id = :tenant)
                ) AS few
            ) <= (SELECT count(*) FROM world_source WHERE tenant_id = :tenant)
        ) AS next
    )
    SELECT id FROM reach
""")

_REFS: Final = text("""
    SELECT ref.id, source.system_key, source.target, ref.entity, ref.record_id, ref.kind,
        ref.group_id,
        ref.kind <> 'company' OR NOT EXISTS (
            SELECT 1 FROM world_link link
            WHERE link.from_ref_id = ref.id AND link.kind = 'belongs_to'
        )
    FROM world_ref ref JOIN world_source source ON source.id = ref.source_id
    WHERE ref.id = ANY (CAST(:ids AS uuid[]))
""")

_KEYS: Final = text(
    "SELECT rule, value, ref_id FROM world_key WHERE ref_id = ANY (CAST(:ids AS uuid[]))"
)

#: On how many records of each place a key is.
_CARRIED: Final = text("""
    SELECT asked.rule, asked.value, source.target, count(DISTINCT (ref.entity, ref.record_id))
    FROM unnest(CAST(:rules AS text[]), CAST(:values AS text[])) AS asked (rule, value)
    CROSS JOIN LATERAL (
        SELECT ref.source_id, ref.entity, ref.record_id
        FROM world_key key JOIN world_ref ref ON ref.id = key.ref_id
        WHERE key.tenant_id = :tenant AND key.rule = asked.rule AND key.value = asked.value
        OFFSET 0
    ) AS ref
    JOIN world_source source ON source.id = ref.source_id
    GROUP BY 1, 2, 3
""")

_CORRECTED: Final = text("""
    SELECT said.a_system_key, said.a_target, said.a_entity, said.a_record_id,
        said.b_system_key, said.b_target, said.b_entity, said.b_record_id, said.verdict
    FROM unnest(CAST(:systems AS text[]), CAST(:places AS text[]), CAST(:entities AS text[]),
        CAST(:records AS text[])) AS own (system_key, target, entity, record_id)
    CROSS JOIN LATERAL (
        SELECT * FROM world_correction
        WHERE tenant_id = :tenant
            AND a_system_key = own.system_key AND a_target = own.target
            AND a_entity = own.entity AND a_record_id = own.record_id
        OFFSET 0
    ) AS said
    ORDER BY said.made_at DESC, said.id DESC
""")

#: Both ends: what a pair with only one here rests on did not change.
_STORED: Final = text("""
    SELECT id, ref_a_id, ref_b_id, rule, certainty FROM world_join
    WHERE ref_a_id = ANY (CAST(:ids AS uuid[])) AND ref_b_id = ANY (CAST(:ids AS uuid[]))
""")

_DROP: Final = text("DELETE FROM world_join WHERE id = ANY (CAST(:ids AS uuid[]))")

_STORE: Final = text("""
    INSERT INTO world_join (id, tenant_id, ref_a_id, ref_b_id, rule, certainty)
    SELECT id, :tenant, a, b, rule, certainty
    FROM unnest(CAST(:ids AS uuid[]), CAST(:a AS uuid[]), CAST(:b AS uuid[]),
        CAST(:rules AS text[]), CAST(:certainties AS text[])) AS made (id, a, b, rule, certainty)
    ON CONFLICT (ref_a_id, ref_b_id)
        DO UPDATE SET rule = excluded.rule, certainty = excluded.certainty
""")

_GROUP: Final = text("""
    UPDATE world_ref SET group_id = made.group_id
    FROM unnest(CAST(:ids AS uuid[]), CAST(:groups AS uuid[])) AS made (id, group_id)
    WHERE world_ref.id = made.id
""")


async def hold(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The organisation's map, until the transaction ends."""
    key = f"world-map:{tenant_id}"
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def rejoin(db: AsyncSession, ref_ids: Collection[uuid.UUID]) -> None:
    """The joins and groups of these references, after they came or changed, and of
    all that hang together with them. For a key one lost, or a reference that is
    gone, those that share it (`sharing`, `remove`)."""
    await db.flush()
    ids = sorted(ref_ids)
    if not ids:
        return
    tenant_id = await db.scalar(
        select(m.WorldRef.tenant_id).where(m.WorldRef.id.in_(ids[:_AT_ONCE])).limit(1)
    )
    if tenant_id is None:
        return
    await hold(db, tenant_id)
    # How far `_REACH` goes the planner guesses far too high: compiling the statement
    # would take longer than running it.
    await db.execute(select(func.set_config("jit", "off", True)))
    for start in range(0, len(ids), _AT_ONCE):
        await _rejoin(db, tenant_id, ids[start : start + _AT_ONCE])


async def _rejoin(db: AsyncSession, tenant_id: uuid.UUID, ids: list[uuid.UUID]) -> None:
    reached = await db.scalars(_REACH, {"ids": ids, "tenant": tenant_id})
    rows = await db.execute(_REFS, {"ids": list(reached)})
    refs = {
        id_: _Ref(id_, system, place, (entity, record_id), kind, group, main)
        for id_, system, place, entity, record_id, kind, group, main in rows.tuples()
    }
    if not refs:
        return
    within = list(refs)
    joined = await db.execute(_STORED, {"ids": within})
    stored = {(a, b): (id_, _Join(rule, how)) for id_, a, b, rule, how in joined.tuples()}
    same, apart = await _corrected(db, tenant_id, refs)
    alike = await _alike(db, tenant_id, refs)
    joins, groups = _things(refs, alike, same, apart)

    if gone := [id_ for pair, (id_, _) in stored.items() if pair not in joins]:
        await db.execute(_DROP, {"ids": gone})
    made = [
        (pair, found)
        for pair, found in joins.items()
        if pair not in stored or stored[pair][1] != found
    ]
    if made:
        await db.execute(
            _STORE,
            {
                "tenant": tenant_id,
                "ids": [uuid7() for _ in made],
                "a": [a for (a, _), _ in made],
                "b": [b for (_, b), _ in made],
                "rules": [found.rule for _, found in made],
                "certainties": [found.certainty for _, found in made],
            },
        )
    moved = [ref.id for ref in refs.values() if ref.group != groups.get(ref.id)]
    if moved:
        await db.execute(_GROUP, {"ids": moved, "groups": [groups.get(id_) for id_ in moved]})


async def _corrected(
    db: AsyncSession, tenant_id: uuid.UUID, refs: Mapping[uuid.UUID, _Ref]
) -> tuple[list[_Pair], set[_Pair]]:
    """What people said of every two of `refs`: the same, the newest first, and not."""
    called: dict[_Name, list[uuid.UUID]] = defaultdict(list)
    for ref in refs.values():
        called[ref.name].append(ref.id)
    systems, places, entities, records = zip(*called, strict=True)
    asked = {"systems": systems, "places": places, "entities": entities, "records": records}
    rows = await db.execute(_CORRECTED, {"tenant": tenant_id, **asked})
    same: list[_Pair] = []
    apart: set[_Pair] = set()
    for *sides, verdict in rows.tuples():
        # Several connections may read a record.
        found = product(called.get(tuple(sides[:4]), ()), called.get(tuple(sides[4:]), ()))
        for a, b in found:
            if verdict == "same":
                same.append(_pair(a, b))
            else:
                apart.add(_pair(a, b))
    return same, apart


# --------------------------------------------------------------- what is one thing


async def _alike(
    db: AsyncSession, tenant_id: uuid.UUID, refs: Mapping[uuid.UUID, _Ref]
) -> dict[_Pair, _Join]:
    """What the keys say of every two of `refs`."""
    rows = await db.execute(_KEYS, {"ids": list(refs)})
    carriers: dict[tuple[str, str], list[_Ref]] = defaultdict(list)
    for rule, value, ref_id in rows.tuples():
        carriers[rule, value].append(refs[ref_id])
    shared = [name for name, some in carriers.items() if len(some) > 1]
    if not shared:
        return {}
    counted: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    asked = {"tenant": tenant_id, "rules": [r for r, _ in shared], "values": [v for _, v in shared]}
    for rule, value, place, count in (await db.execute(_CARRIED, asked)).tuples():
        counted[rule, value][place] = count
    found: dict[_Pair, _Join] = {}
    for rule, value in shared:
        in_place = counted[rule, value]
        total = sum(in_place.values())
        if (total**2 - sum(count**2 for count in in_place.values())) // 2 > MOST_PAIRS:
            continue
        once = max(in_place.values()) == 1
        for a, b in _comparable(carriers[rule, value], in_place):
            if (certainty := _certainty(rule, value, a, b, once=once)) is None:
                continue
            pair, said = _pair(a.id, b.id), _Join(rule, certainty)
            if pair not in found or said.strength > found[pair].strength:
                found[pair] = said
    return found


def _comparable(some: list[_Ref], in_place: Mapping[str, int]) -> Iterable[tuple[_Ref, _Ref]]:
    """Two of one kind: a company is no person, whatever they share."""
    places: dict[tuple[str, str], list[_Ref]] = defaultdict(list)
    for ref in some:
        places[ref.kind, ref.place].append(ref)
    for (kind, place), here in places.items():
        for (other_kind, other), there in places.items():
            if other_kind == kind and place < other:
                yield from ((a, b) for a in here for b in there)
        if in_place[place] <= MOST_ALIKE:
            yield from combinations(here, 2)


def _certainty(
    rule: str, value: str, a: _Ref, b: _Ref, *, once: bool
) -> Literal["sure", "likely"] | None:
    """`once`: no system has the key on two records, of whatever kind."""
    if rule == "mail" and a.kind == "person" and _stands_for_the_company(value):
        return None
    main = a.main and b.main
    if a.place == b.place:
        # One record read by two connections, or a company and its daughters: the
        # system has said what they are.
        return "likely" if main and a.record != b.record else None
    if not once:
        return "likely"
    if rule == "vat" and a.kind == "company" and main and value[:2].isalpha():
        # Without its country a number may be another company's elsewhere.
        return "sure"
    if rule == "mail" and a.kind == "person" and not _may_be_the_company(value):
        return "sure"
    return "likely"


def _things(
    refs: Mapping[uuid.UUID, _Ref],
    alike: Mapping[_Pair, _Join],
    same: Iterable[_Pair],
    apart: Collection[_Pair],
) -> tuple[dict[_Pair, _Join], dict[uuid.UUID, uuid.UUID]]:
    """The joins to store, and the group of every reference that has one. `same`:
    the newest first."""
    joins = {pair: found for pair, found in alike.items() if pair not in apart}
    said = _Sets(refs)
    for a, b in same:
        # Two that somebody told apart stay apart, by whatever way they would meet.
        ends = {said.of(a), said.of(b)}
        clash = len(ends) > 1 and any({said.of(x), said.of(y)} == ends for x, y in apart)
        joins[a, b] = _Join(BY_PERSON, "likely" if clash else "confirmed")
        if not clash:
            said.unite(a, b)

    sure = [pair for pair, found in joins.items() if found.certainty == "sure"]
    all_ = _Sets(refs)
    for id_ in refs:
        all_.unite(id_, said.of(id_))
    for a, b in sure:
        all_.unite(a, b)
    # Which of the automatic joins is the wrong one, nobody can tell.
    doubtful = {all_.of(a) for a, b in apart if all_.of(a) == all_.of(b)}
    seen: dict[tuple[uuid.UUID, str], _Ref] = {}
    for ref in refs.values():
        first = seen.setdefault((all_.of(ref.id), ref.place), ref)
        if first.record != ref.record and said.of(first.id) != said.of(ref.id):
            doubtful.add(all_.of(ref.id))
    for a, b in sure:
        if said.of(a) == said.of(b):
            continue
        if all_.of(a) in doubtful:
            joins[a, b] = _Join(joins[a, b].rule, "likely")
    for (a, b), found in joins.items():
        if found.certainty == "sure":
            said.unite(a, b)
    members: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for id_ in refs:
        members[said.of(id_)].append(id_)
    return joins, {id_: min(ids) for ids in members.values() if len(ids) > 1 for id_ in ids}


class _Sets:
    """Which are one, as more and more are united."""

    def __init__(self, ids: Iterable[uuid.UUID]) -> None:
        self._up = {id_: id_ for id_ in ids}

    def of(self, id_: uuid.UUID) -> uuid.UUID:
        while (up := self._up[id_]) != id_:
            self._up[id_] = id_ = self._up[up]
        return id_

    def unite(self, a: uuid.UUID, b: uuid.UUID) -> None:
        self._up[self.of(a)] = self.of(b)


def _pair(a: uuid.UUID, b: uuid.UUID) -> _Pair:
    return (a, b) if a < b else (b, a)


# ----------------------------------------------------------------- what goes away


async def sharing(
    db: AsyncSession, tenant_id: uuid.UUID, keys: Collection[tuple[str, str]]
) -> set[uuid.UUID]:
    """For `rejoin`, one reference that has it for each of the keys that others
    lost."""
    if not keys:
        return set()
    rows = await db.scalars(
        text("""
            SELECT DISTINCT ON (key.rule, key.value) key.ref_id
            FROM unnest(CAST(:rules AS text[]), CAST(:values AS text[])) AS lost (rule, value)
            JOIN world_key key ON key.tenant_id = :tenant
                AND key.rule = lost.rule AND key.value = lost.value
        """),
        {"tenant": tenant_id, "rules": [r for r, _ in keys], "values": [v for _, v in keys]},
    )
    return set(rows)


async def remove(
    db: AsyncSession, source: m.WorldSource, ids: Collection[uuid.UUID] | None = None
) -> int:
    """References of a source (None: all), out of the map and out of the things they
    were part of. Keys, links, joins and events go with them. `source`: held."""
    await db.flush()
    await hold(db, source.tenant_id)
    of_it = "source_id = :source" + ("" if ids is None else " AND id = ANY (CAST(:ids AS uuid[]))")
    asked: dict[str, Any] = {"source": source.id} | ({} if ids is None else {"ids": list(ids)})
    # Those that stay and shared a key or a join with one.
    left = await db.scalars(
        text(f"""
            WITH gone AS MATERIALIZED (SELECT id FROM world_ref WHERE {of_it}), beside (id) AS (
                (SELECT DISTINCT ON (own.rule, own.value) other.ref_id
                FROM gone JOIN world_key own ON own.ref_id = gone.id
                JOIN world_key other ON other.tenant_id = own.tenant_id
                    AND other.rule = own.rule AND other.value = own.value
                WHERE NOT EXISTS (SELECT 1 FROM gone too WHERE too.id = other.ref_id))
                UNION SELECT j.ref_b_id FROM gone JOIN world_join j ON j.ref_a_id = gone.id
                UNION SELECT j.ref_a_id FROM gone JOIN world_join j ON j.ref_b_id = gone.id
            )
            SELECT id FROM beside
            WHERE NOT EXISTS (SELECT 1 FROM gone too WHERE too.id = beside.id)
        """),
        asked,
    )
    beside = set(left)
    removed = await db.scalars(text(f"DELETE FROM world_ref WHERE {of_it} RETURNING id"), asked)
    count = len(removed.all())
    await rejoin(db, beside)
    return count


# ---------------------------------------------------------------- what people say


async def correct(
    db: AsyncSession,
    *,
    actor: Principal,
    a: uuid.UUID,
    b: uuid.UUID,
    verdict: Literal["same", "different"],
) -> None:
    """`actor` says that two references are the same thing, or not. The caller has
    checked that they may, and that they see both. Raises LookupError where one is
    not there, ValueError for one record given twice (two connections may read it).

    "same" joins them unless that would bring together two that somebody told apart:
    it is kept, but shown as a suggestion until that is taken back."""
    from oc8.data_rights.systems import member_of

    await db.flush()
    # Before the member's row, as in `sources`.
    await hold(db, actor.tenant_id)
    member = await member_of(db, actor)
    ref, source, said = m.WorldRef, m.WorldSource, m.WorldCorrection
    name = (source.system_key, source.target, ref.entity, ref.record_id)
    there = select(ref.id, *name).join(source, source.id == ref.source_id)
    there = there.where(ref.tenant_id == actor.tenant_id)
    rows = await db.execute(there.where(ref.id.in_([a, b])))
    names = {row[0]: tuple(row[1:]) for row in rows.tuples()}
    if names.keys() != {a, b}:
        raise LookupError("no such reference")
    first, second = sorted((names[a], names[b]))
    if first[1:] == second[1:]:
        raise ValueError("one record")
    sides = zip(("a", "b"), (first, second), strict=True)
    parts = ("system_key", "target", "entity", "record_id")
    values = {
        f"{side}_{part}": value
        for side, of_it in sides
        for part, value in zip(parts, of_it, strict=True)
    }
    # Not `now()`: of two in one transaction the later one counts.
    judged = {"verdict": verdict, "member_id": member, "made_at": func.clock_timestamp()}
    correction_id = await db.scalar(
        insert(said)
        .values(id=uuid7(), tenant_id=actor.tenant_id, **values, **judged)
        .on_conflict_do_update(constraint="uq_world_correction_pair", set_=judged)
        .returning(said.id)
    )
    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type="operator",
        actor_id=member,
        category="world",
        action="world.corrected",
        # Not which records: whoever reads the audit may not see them.
        resource={"correction_id": str(correction_id), "verdict": verdict},
        principal=actor,
    )
    # Several connections may read the same record.
    await rejoin(db, set(await db.scalars(there.where(tuple_(*name).in_([first, second])))))


__all__ = ["correct", "hold", "normalise", "rejoin", "remove", "sharing"]
