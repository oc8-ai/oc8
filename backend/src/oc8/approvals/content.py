"""Who may read what an approval card says (ruling R97).

A card quotes the work that raised it, so its words are for whoever may read
that work (`data_rights.results`), and for whoever may decide it while it
waits: nobody decides blind. The one exception is what is somebody's own, their
appointments and mails (`in_part_for_one_alone`): that is told to nobody else, unless they
sent it off themselves (`approvals.repo.SENT_BY_ITS_PERSON`). While a system a card was
worded from is blocked, it is told to nobody (`closed_cards`). Everybody else
who sees the card learns its kind, agent, department, state and times, and who
decided it. This only withholds; whether somebody sees a card at all is `approvals.repo`'s to say.

Every place that sends a card or its words asks here."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.repo import (
    SENT_BY_ITS_PERSON,
    cards_told_of,
    direct_access_owner,
    is_member_owned,
    run_behind,
)
from oc8.authz.scope import DecisionActor
from oc8.data_rights.results import (
    closed_flows,
    closed_runs,
    flows_hidden,
    for_one_alone,
    hidden_among,
)
from oc8.data_rights.touched import (
    FLOW_AREAS_KEY,
    KNOWLEDGE_MARKS,
    NO_MARK,
    Mark,
    flow_mark,
    flows_agent_runs,
    mark_of,
    of_systems,
    run_is_marked,
    runs_mark,
)
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.world.own import holds_own

logger = logging.getLogger(__name__)


@dataclass
class _Work:
    """What raised the cards, by card."""

    runs: dict[uuid.UUID, set[uuid.UUID]] = field(default_factory=dict)
    #: The flow run's id, whether or not there still is one.
    flows: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict)
    flow_runs: dict[uuid.UUID, m.FlowRun] = field(default_factory=dict)
    #: The cards whose run or flow run nobody finds any more. What it had read
    #: cannot be told, so it may have been anything.
    lost: frozenset[uuid.UUID] = frozenset()


async def lost_runs(db: AsyncSession, run_ids: set[uuid.UUID]) -> set[uuid.UUID]:
    """Those of the runs that are not there any more."""
    if not run_ids:
        return set()
    return run_ids - set(
        await db.scalars(select(m.AgentRun.id).where(one_of(m.AgentRun.id, run_ids)))
    )


async def _work_behind(db: AsyncSession, cards: Sequence[m.ApprovalRequest]) -> _Work:
    """The flow run a card names, or the run it names, or else every run of its
    task that read anything: in at most three queries for all the cards."""
    work = _Work()
    of_task: dict[uuid.UUID, list[uuid.UUID]] = {}
    for card in cards:
        payload = card.payload or {}
        if (flow_run_id := uuid_or_none(payload.get("flow_run_id"))) is not None:
            work.flows[card.id] = flow_run_id
        elif (run_id := run_behind(payload)) is not None:
            work.runs[card.id] = {run_id}
        elif card.task_id is not None:
            of_task.setdefault(card.task_id, []).append(card.id)
    lost = await lost_runs(db, set().union(*work.runs.values()))
    if work.flows:
        found = await db.scalars(select(m.FlowRun).where(one_of(m.FlowRun.id, work.flows.values())))
        work.flow_runs = {flow_run.id: flow_run for flow_run in found}
    work.lost = frozenset(
        {card_id for card_id, of_card in work.runs.items() if of_card & lost}
        | {card_id for card_id, flow in work.flows.items() if flow not in work.flow_runs}
    )
    if of_task:
        rows = await db.execute(
            select(m.AgentRun.task_id, m.AgentRun.id).where(
                one_of(m.AgentRun.task_id, of_task), run_is_marked()
            )
        )
        for task_id, run_id in rows:
            for card_id in of_task[task_id]:
                work.runs.setdefault(card_id, set()).add(run_id)
    return work


async def work_of(
    db: AsyncSession, card: m.ApprovalRequest
) -> tuple[list[m.AgentRun], list[m.FlowRun], bool]:
    """The run or the flow run `card` names, and whether it is not to be found any more. Not
    the runs of its task: which of them raised it, nobody can tell."""
    work = await _work_behind(db, [card])
    if run_behind(card.payload or {}) is None:
        return [], list(work.flow_runs.values()), bool(work.lost)
    named = work.runs.get(card.id, set())
    runs = await db.scalars(select(m.AgentRun).where(one_of(m.AgentRun.id, named)))
    return list(runs), list(work.flow_runs.values()), bool(work.lost)


async def mark_behind(db: AsyncSession, cards: Sequence[m.ApprovalRequest]) -> Mark:
    """What the work that raised these cards read: whoever is told their words
    holds it too."""
    return await _mark_of(db, await _work_behind(db, cards))


async def _mark_of(db: AsyncSession, work: _Work) -> Mark:
    mark = await runs_mark(db, set().union(*work.runs.values())) if work.runs else NO_MARK
    for flow_run in work.flow_runs.values():
        mark |= await flow_mark(db, flow_run)
    return mark


async def read_data(db: AsyncSession, card: m.ApprovalRequest) -> bool:
    """Whether the work that raised the card read anything released area by
    area, or knowledge above the usual class. Work that is gone may have."""
    work = await _work_behind(db, [card])
    if work.lost:
        return True
    entries = (await _mark_of(db, work)).entries
    return bool(of_systems(entries)) or not entries.isdisjoint(KNOWLEDGE_MARKS)


async def yes_if_unknown(
    db: AsyncSession, card: m.ApprovalRequest, question: Callable[[], Awaitable[object]]
) -> bool:
    """The answer to `read_data` or `withheld_from` where somebody is told of the
    card: they are told even if it cannot be found out, but not what it says. In
    a savepoint, as a statement that failed would take the telling with it."""
    try:
        async with db.begin_nested():
            return bool(await question())
    except Exception:
        logger.warning("could not find out what card %s was raised for", card.id, exc_info=True)
        return True


def _not_sent(cards: Sequence[m.ApprovalRequest]) -> list[m.ApprovalRequest]:
    """Those of `cards` whose words nobody sent off as their own."""
    return [card for card in cards if card.action_type not in SENT_BY_ITS_PERSON]


async def withheld_from(
    db: AsyncSession, cards: Sequence[m.ApprovalRequest], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those of `cards` raised by work whose content the member may not see,
    whether or not they may decide them: what a card says goes to a model, or
    is about something already decided. One its person sent off too: a model is
    told no more of it than of any other."""
    work = await _work_behind(db, cards)
    runs = await hidden_among(db, set().union(*work.runs.values()), member_id=member_id)
    flows = await flows_hidden(db, list(work.flow_runs.values()), member_id=member_id)
    return frozenset(
        {card_id for card_id, of_card in work.runs.items() if of_card & runs}
        | {card_id for card_id, flow_run_id in work.flows.items() if flow_run_id in flows}
        | work.lost
    )


async def in_part_for_one_alone(
    db: AsyncSession, cards: Sequence[m.ApprovalRequest]
) -> frozenset[uuid.UUID]:
    """Those of `cards` whose work was told of a member's own appointments or mails. Who
    is not that member never reads them, not to decide them either. In at most three
    queries more than `_work_behind`, for all the cards."""
    work = await _work_behind(db, _not_sent(cards))
    of_flows = await flows_agent_runs(db, list(work.flow_runs.values()))
    runs = set().union(*work.runs.values(), *of_flows.values())
    alone = (await for_one_alone(db, runs)).keys()
    flows = {
        id_
        for id_, flow_run in work.flow_runs.items()
        if of_flows[id_] & alone
        or holds_own(mark_of((flow_run.context or {}).get(FLOW_AREAS_KEY)).entries)
    }
    return frozenset(
        {card_id for card_id, of_card in work.runs.items() if of_card & alone}
        | {card_id for card_id, flow in work.flows.items() if flow in flows}
    )


async def closed_cards(
    db: AsyncSession, cards: Sequence[m.ApprovalRequest]
) -> frozenset[uuid.UUID]:
    """Those of `cards` with words from a system an administrator has blocked since
    (`results.closed_runs`): nobody reads them, not to decide them either, and they can only
    be rejected until the block ends."""
    if not cards:
        return frozenset()
    work, tenant_id = await _work_behind(db, cards), cards[0].tenant_id
    runs = await closed_runs(db, set().union(*work.runs.values()), tenant_id=tenant_id)
    flows = await closed_flows(db, list(work.flow_runs.values()), tenant_id=tenant_id)
    return frozenset(
        {card_id for card_id, of_card in work.runs.items() if of_card & runs}
        | {card_id for card_id, flow in work.flows.items() if flow in flows}
    )


@dataclass(frozen=True)
class Kept:
    """Of some cards, what is not told to a reader."""

    hidden: frozenset[uuid.UUID]
    #: Those of `hidden` they are to decide all the same: a part is for another person
    #: alone, or `blocked`. They have to be told that something is missing.
    part: frozenset[uuid.UUID] = frozenset()
    #: Those of `hidden` nobody reads for now (`closed_cards`).
    blocked: frozenset[uuid.UUID] = frozenset()


async def hidden_cards(
    db: AsyncSession, cards: Sequence[m.ApprovalRequest], *, reader: DecisionActor | None
) -> frozenset[uuid.UUID]:
    """Those of `cards` whose content the reader does not get. None: somebody
    who is no member."""
    return (await kept_from(db, cards, reader=reader)).hidden


async def kept_from(
    db: AsyncSession, cards: Sequence[m.ApprovalRequest], *, reader: DecisionActor | None
) -> Kept:
    member_id = reader.member.id if reader is not None else None
    withheld = await withheld_from(db, cards, member_id=member_id)
    if reader is None or not withheld:
        return Kept(withheld)
    # Imported here: the funnel asks this module what a card's work read.
    from oc8.approvals.service import may_decide_approval

    # Once for all the cards alike, not per card: this is all of a card that
    # `decision_refusal` looks at.
    decides: dict[tuple[object, ...], bool] = {}
    own = await in_part_for_one_alone(
        db, [c for c in cards if c.id in withheld and c.status == "pending"]
    )
    blocked = await closed_cards(db, [c for c in cards if c.id in withheld])
    hidden: set[uuid.UUID] = set()
    undecided: set[uuid.UUID] = set()
    for card in cards:
        if card.id not in withheld:
            continue
        # What was sent off to whoever decides stays theirs to read after that.
        if card.status == "pending" or card.action_type in SENT_BY_ITS_PERSON:
            alike = (
                card.department_id,
                card.action_type,
                is_member_owned(card),
                direct_access_owner(card),
                isinstance((card.payload or {}).get("direct_access"), dict),
            )
            if alike not in decides:
                decides[alike] = await may_decide_approval(db, card, actor=reader)
            if decides[alike] and card.id not in own | blocked:
                continue
            if decides[alike] and card.status == "pending":
                undecided.add(card.id)
        hidden.add(card.id)
    return Kept(frozenset(hidden), frozenset(undecided), blocked)


async def hidden_of_told(
    db: AsyncSession,
    approval_ids: set[uuid.UUID],
    *,
    tenant_id: uuid.UUID,
    reader: DecisionActor | None,
) -> dict[uuid.UUID, str]:
    """Of the cards a notice or the audit log is about, those whose content is
    not the reader's (any more), with their status."""
    cards = await cards_told_of(db, approval_ids, tenant_id=tenant_id)
    hidden = await hidden_cards(db, cards, reader=reader)
    return {card.id: card.status for card in cards if card.id in hidden}
