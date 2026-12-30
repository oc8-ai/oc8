"""Whose words Oscar's proposals carry on: a department's goal, a dashboard's title and an
agent's rules may be worded in one person's chat from what that chat read, and are read in
everybody's. So whoever is told them holds what the run that proposed them had read.

The proposals are kept, and say which run each is of (`CopilotProposal.run_id`). A goal a
person edited brings what Oscar's did for as long as something of his is left in it
(`_is_left_in`), like a note they reworded; one of their own brings nothing. Dashboards and
the rules marked as Oscar's come from nowhere else, so where none is found, or its run is not
known or gone, they count as a note of unknown origin does (`memory.router.marks_of_notes`)."""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any, Final

from sqlalchemy import Select, Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.copilot.guardrail_rules import SYSTEM_RULE_PREFIX, RuleInput
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.data_rights.touched import (
    CONFIDENTIAL_KNOWLEDGE,
    NO_MARK,
    OUTSIDE_WORDS,
    PRIVATE_WORDS,
    Mark,
    knowledge_not_said,
    knowledge_there_is,
    member_of,
    runs_mark,
    take_over,
)
from oc8.db.lists import one_of
from oc8.guardrails.model import GuardrailRule, parse_guardrails, rule_hash

#: The kinds only Oscar makes, in a person's chat.
_CARDS: Final = ("agent_builder", "solution")

#: A longer text is not compared. Ten times what Oscar may propose.
_MOST_COMPARED: Final = 20_000
#: A number as one, with its points and commas, or a word.
_WORDS: Final = re.compile(r"\d+(?:[.,:/-]\d+)*|[^\W\d_]+")
#: Of the shorter text this much is in the other: so many of its words, or, where they are
#: inflected or the script has no spaces, of its runs of letters.
_WORDS_SHARED: Final = 0.4
_RUN: Final = 5
_RUNS_SHARED: Final = 0.25
#: Of Oscar's text this much is in the goal of another department: it was carried over.
_CARRIED_OVER: Final = 0.8


async def mark_of_goals(
    db: AsyncSession, tenant_id: uuid.UUID, department_ids: Collection[uuid.UUID]
) -> Mark:
    """What the goals of these departments bring: of Oscar's for the same department what is
    left in them, and of his for any other one what was taken over nearly as it is."""
    departments = [
        (str(row.id), row.goal, row.created_at)
        for row in await db.execute(
            select(m.Department.id, m.Department.goal, m.Department.created_at).where(
                m.Department.tenant_id == tenant_id, one_of(m.Department.id, department_ids)
            )
        )
        if row.goal and row.goal.strip()
    ]
    if not departments:
        return NO_MARK
    told = CopilotOperation.configuration
    rows = await db.execute(
        _by_oscar(
            tenant_id,
            ("department.create", "department.update"),
            told["goal"].astext,
            CopilotProposal.run_id,
            told["departmentId"].astext,
            CopilotProposal.created_at,
        )
    )
    runs: set[uuid.UUID | None] = set()
    applied = [(row, _Wording(row[0])) for row in rows if row[0]]
    for own_id, goal, made_at in departments:
        now = _Wording(goal)
        for (said, run_id, of, proposed_at), wording in applied:
            # Which one a proposal made is not recorded. None that was there before it.
            its_own = of == own_id if of is not None else made_at >= proposed_at
            left = _is_left_in if its_own else _is_carried_over
            if said == goal or left(wording, now):
                runs.add(run_id)
    return await _mark(db, runs)


async def mark_of_boards(
    db: AsyncSession, tenant_id: uuid.UUID, boards: Collection[m.DataBoard]
) -> Mark:
    """What the titles of these dashboards bring."""
    titles = {board.title for board in boards}
    if not titles:
        return NO_MARK
    said = CopilotOperation.configuration["title"].astext
    applied = await _applied(db, tenant_id, ("board.create", "board.update"), said)
    runs = {run_id for title, run_id in applied if title in titles}
    unknown = titles - {title for title, _ in applied}
    if unknown:
        runs.add(None)
        now = [_Wording(title) for title in unknown]
        for title, run_id in applied:
            wording = _Wording(title)
            if any(_is_left_in(wording, one) for one in now):
                runs.add(run_id)
    return await _mark(db, runs)


class _Wording:
    """What of a text is compared: not its case, spaces or punctuation."""

    def __init__(self, text: str) -> None:
        self.too_long = len(text) > _MOST_COMPARED
        # Some programs write an umlaut as two characters.
        found = _WORDS.findall(unicodedata.normalize("NFKC", text[:_MOST_COMPARED]))
        words = [re.sub(r"\D", "", word) or word.casefold() for word in found]
        self.words = frozenset(words)
        self.letters = "".join(words)
        ends = max(1, len(self.letters) - _RUN + 1)
        self.runs = frozenset(self.letters[i : i + _RUN] for i in range(ends))
        #: Names, for what can be told of them, and numbers. The short ones only count as
        #: a word of their own: "IT" is in every other word.
        self.telling: set[str] = set()
        self.telling_short: set[str] = set()
        for word, written in zip(words, found, strict=True):
            number = word[0].isdigit()
            if len(word) > (2 if number else 3) and not written[0].islower():
                self.telling.add(word)
            elif len(word) > 1 and (number or written.isupper()):
                self.telling_short.add(word)


def _is_left_in(said: _Wording, now: _Wording) -> bool:
    """Whether something of what Oscar `said` is left in the text as it is `now`. Rather once
    too often: a wrong yes keeps an answer from a messenger, a wrong no sends it there.
    Accepted: a translation with no name or number in common is not recognised."""
    if not said.words:
        return False
    if now.too_long:
        return True
    if not now.words:
        return False
    return (
        any(word in now.letters for word in said.telling)
        or not said.telling_short.isdisjoint(now.words)
        or _shared(said.words, now.words) >= _WORDS_SHARED
        or _shared(said.runs, now.runs) >= _RUNS_SHARED
    )


def _is_carried_over(said: _Wording, now: _Wording) -> bool:
    """Whether nearly all of what Oscar `said` is in the text of another department. A name
    alone does not tell: two departments of a company have those in common."""
    return bool(said.words) and (
        now.too_long
        or len(said.words & now.words) >= _CARRIED_OVER * len(said.words)
        or len(said.runs & now.runs) >= _CARRIED_OVER * len(said.runs)
    )


def _shared(one: frozenset[str], other: frozenset[str]) -> float:
    return len(one & other) / min(len(one), len(other))


async def mark_of_rules(db: AsyncSession, agent: m.Agent) -> Mark:
    """What the rules of `agent`'s that Oscar proposed bring
    (`guardrail_rules.copilot_rule_lines`)."""
    held = parse_guardrails(agent.guardrails or None, strict=False)
    # oc8 words its own itself.
    own = [
        rule
        for rule in held.rules
        if rule.origin == "copilot" and not rule.id.startswith(SYSTEM_RULE_PREFIX)
    ]
    if not own:
        return NO_MARK
    operation = CopilotOperation.configuration
    changes = await _applied(db, agent.tenant_id, ("agent.guardrails.set",), operation["upsert"])
    created = await _applied(
        db, agent.tenant_id, ("agent.create",), operation["guardrails"]["rules"]
    )
    of_rule = {rule.id: _Written() for rule in own}
    for items, run_id in [*changes, *created]:
        for item in items if isinstance(items, list) else ():
            rule = next((r for r in own if isinstance(item, dict) and r.id == item.get("id")), None)
            if rule is not None:
                of_rule[rule.id].add(run_id, as_it_is=_is(rule, item))
    return await _mark(db, [run_id for written in of_rule.values() for run_id in written.runs])


class _Written:
    """The runs that proposed a rule. Another agent's may have the same id, so those of the
    rule as it is count, and all of that id only where it is in none."""

    def __init__(self) -> None:
        self._exact: list[uuid.UUID | None] = []
        self._others: list[uuid.UUID | None] = []

    def add(self, run_id: uuid.UUID | None, *, as_it_is: bool) -> None:
        (self._exact if as_it_is else self._others).append(run_id)

    @property
    def runs(self) -> list[uuid.UUID | None]:
        return self._exact or self._others or [None]


def _is(rule: GuardrailRule, item: Mapping[str, Any]) -> bool:
    try:
        proposed = RuleInput.model_validate(item).rule(accepted=True)
    except ValueError:
        return False
    return proposed.text == rule.text and rule_hash(proposed) == rule_hash(rule)


async def _applied(
    db: AsyncSession, tenant_id: uuid.UUID, types: Collection[str], said: Any
) -> list[tuple[Any, uuid.UUID | None]]:
    """What Oscar's applied operations of these types say, each with the run that proposed it."""
    rows = await db.execute(_by_oscar(tenant_id, types, said, CopilotProposal.run_id))
    return [(value, run_id) for value, run_id in rows if value is not None]


def _by_oscar(tenant_id: uuid.UUID, types: Collection[str], *told: Any) -> Select[Any]:
    """Of the applied operations of these types. Not those a person, or a program of theirs,
    sent in without Oscar."""
    by_oscar = or_(
        CopilotProposal.kind.in_(_CARDS),
        CopilotProposal.run_id.is_not(None),
        CopilotProposal.created_by.in_(
            select(cast(m.Agent.id, Text)).where(m.Agent.is_tenant_assistant.is_(True))
        ),
    )
    return (
        select(*told)
        .join(CopilotProposal, CopilotProposal.id == CopilotOperation.proposal_id)
        .where(
            CopilotOperation.tenant_id == tenant_id,
            CopilotOperation.operation_type.in_(types),
            CopilotProposal.tenant_id == tenant_id,
            CopilotProposal.status == "applied",
            by_oscar,
        )
    )


async def _mark(db: AsyncSession, run_ids: Collection[uuid.UUID | None]) -> Mark:
    named = {run_id for run_id in run_ids if run_id is not None}
    there = set(await db.scalars(select(m.AgentRun.id).where(one_of(m.AgentRun.id, named))))
    mark = await runs_mark(db, there)
    entries = mark.entries | await knowledge_not_said(db, there)
    if None in run_ids or named - there:
        entries |= {OUTSIDE_WORDS} | await knowledge_there_is(db)
    # The words were made known to whoever sees the department, the dashboard or the agent:
    # that they came from somebody's own mail or chat keeps them from no colleague there. A
    # messenger is not in oc8.
    own = {entry for entry in entries if member_of(entry) is not None}
    entries = entries - own - {PRIVATE_WORDS} | ({CONFIDENTIAL_KNOWLEDGE} if own else set())
    return replace(mark, entries=entries)


async def take_over_wording(db: AsyncSession, run: m.AgentRun | None, mark: Mark) -> None:
    """`run` is told words that bring `mark`. The person it answers may read them in oc8
    themselves, so its answer stays theirs to see (`results.hidden_runs`)."""
    if run is not None and mark.entries:
        await take_over(db, run, mark.entries, readers=mark.readers)
