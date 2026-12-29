"""Whose words Oscar's proposals carry on: a department's goal, a dashboard's title and an
agent's rules may be worded in one person's chat from what that chat read, and are read in
everybody's. So whoever is told them holds what the run that proposed them had read.

The proposals are kept, and say which run each is of (`CopilotProposal.run_id`). A goal in no
applied one a person wrote, and it brings nothing. Dashboards and the rules marked as Oscar's
come from nowhere else, so where none is found, or its run is not known or gone, they count
as a note of unknown origin does (`memory.router.marks_of_notes`)."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from typing import Any, Final

from sqlalchemy import Text, cast, or_, select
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


async def mark_of_goals(
    db: AsyncSession, tenant_id: uuid.UUID, goals: Iterable[str | None]
) -> Mark:
    """What these goals of departments bring."""
    asked = {goal for goal in goals if goal}
    if not asked:
        return NO_MARK
    found = await _applied(
        db,
        tenant_id,
        ("department.create", "department.update"),
        CopilotOperation.configuration["goal"].astext,
        among=asked,
    )
    return await _mark(db, [run_id for _, run_id in found])


async def mark_of_boards(
    db: AsyncSession, tenant_id: uuid.UUID, boards: Collection[m.DataBoard]
) -> Mark:
    """What the titles of these dashboards bring."""
    titles = {board.title for board in boards}
    if not titles:
        return NO_MARK
    found = await _applied(
        db,
        tenant_id,
        ("board.create", "board.update"),
        CopilotOperation.configuration["title"].astext,
        among=titles,
    )
    nowhere = titles - {title for title, _ in found}
    return await _mark(db, [*(run_id for _, run_id in found), *(None for _ in nowhere)])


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
    db: AsyncSession,
    tenant_id: uuid.UUID,
    types: Collection[str],
    said: Any,
    *,
    among: Collection[str] | None = None,
) -> list[tuple[Any, uuid.UUID | None]]:
    """What the applied operations of these types say, each with the run that proposed it.
    Not those a person, or a program of theirs, sent in without Oscar."""
    by_oscar = or_(
        CopilotProposal.kind.in_(_CARDS),
        CopilotProposal.run_id.is_not(None),
        CopilotProposal.created_by.in_(
            select(cast(m.Agent.id, Text)).where(m.Agent.is_tenant_assistant.is_(True))
        ),
    )
    rows = await db.execute(
        select(said, CopilotProposal.run_id)
        .join(CopilotProposal, CopilotProposal.id == CopilotOperation.proposal_id)
        .where(
            CopilotOperation.tenant_id == tenant_id,
            CopilotOperation.operation_type.in_(types),
            CopilotProposal.tenant_id == tenant_id,
            CopilotProposal.status == "applied",
            by_oscar,
            *([] if among is None else [one_of(said, among)]),
        )
    )
    return [(value, run_id) for value, run_id in rows if value is not None]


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
