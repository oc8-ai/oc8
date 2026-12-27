"""One statement takes 32,767 parameters at most. What an organisation gathers
without end (runs, flows, a chat's messages) is asked for as one list."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Final

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.v1.handoffs import _hidden_from
from oc8.approvals.content import hidden_cards, lost_runs, mark_behind
from oc8.backup.oscar import left_out
from oc8.chat.told import hidden_messages
from oc8.copilot.privacy import oscar_run_members
from oc8.data_rights.results import flows_hidden, hidden_among, stages_hidden
from oc8.data_rights.touched import OUTSIDE_WORDS, PRIVATE_WORDS, run_entries, runs_mark
from oc8.runtime.approval_resume import runs_of_decided_approvals
from oc8.runtime.person import whose_runs
from tests.data_rights.test_touched import Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

TOO_MANY: Final = 33_000


def _ids() -> set[uuid.UUID]:
    return {uuid.uuid4() for _ in range(TOO_MANY)}


def _flows() -> list[m.FlowRun]:
    return [m.FlowRun(id=one, context={}) for one in _ids()]


def _cards(payload: Callable[[], dict[str, Any]]) -> list[m.ApprovalRequest]:
    return [
        m.ApprovalRequest(
            id=one, title="t", status="approved", action_type="decision", payload=payload()
        )
        for one in _ids()
    ]


def _of_tasks() -> list[m.ApprovalRequest]:
    cards = _cards(dict)
    for card in cards:
        card.task_id = uuid.uuid4()
    return cards


def _messages() -> list[m.ChatMessage]:
    chat = uuid.uuid4()
    return [m.ChatMessage(id=one, session_id=chat, role="user") for one in _ids()]


ASKS: Final[dict[str, Callable[[AsyncSession, uuid.UUID], Awaitable[Any]]]] = {
    "hidden_among": lambda db, who: hidden_among(db, _ids(), member_id=who),
    "whose_runs": lambda db, _: whose_runs(db, _ids()),
    "stages_hidden": lambda db, who: stages_hidden(db, _flows(), member_id=who),
    "flows_hidden": lambda db, who: flows_hidden(db, _flows(), member_id=who),
    "run_entries": lambda db, _: run_entries(db, _ids()),
    "runs_mark": lambda db, _: runs_mark(db, _ids()),
    "cards_of_flows": lambda db, _: hidden_cards(
        db, _cards(lambda: {"flow_run_id": str(uuid.uuid4())}), reader=None
    ),
    "cards_of_runs": lambda db, _: mark_behind(db, _cards(lambda: {"run_id": str(uuid.uuid4())})),
    "cards_of_tasks": lambda db, _: hidden_cards(db, _of_tasks(), reader=None),
    "lost_runs": lambda db, _: lost_runs(db, _ids()),
    "oscar_run_members": lambda db, _: oscar_run_members(db, _ids()),
    "runs_of_decided_approvals": lambda db, _: runs_of_decided_approvals(db, _ids()),
    "hidden_messages": lambda db, who: hidden_messages(db, _messages(), member_id=who),
}


@pytest.mark.parametrize("ask", ASKS)
async def test_more_ids_than_a_statement_has_parameters(office: Office, ask: str) -> None:
    async with office.world.app_session(office.world.tenant) as db:
        await ASKS[ask](db, office.ben)


@pytest.mark.parametrize("behind", ["source_task_id", "flow_run_id"])
async def test_a_long_list_of_handoffs(office: Office, behind: str) -> None:
    reader = await office.world.actor(office.ben)
    handoffs = [m.Handoff(id=one, **{behind: uuid.uuid4()}) for one in _ids()]
    async with office.world.app_session(office.world.tenant) as db:
        assert await _hidden_from(db, reader.principal, handoffs) == frozenset()


async def test_a_backup_of_many_pins(office: Office) -> None:
    async with office.world.app_session(office.world.tenant) as db:
        db.add(
            m.ChatSession(
                tenant_id=office.world.tenant,
                agent_id=office.agent.id,
                member_id=office.ben,
                pinned_refs=[{"kind": "run", "id": str(one)} for one in _ids()],
            )
        )
        await db.flush()
        assert (await left_out(db, tenant_id=office.world.tenant)).pinned == set()


async def test_the_mark_of_a_run_is_found_among_many(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        assert await hidden_among(db, _ids() | {run_id}, member_id=office.ben) == {run_id}
        # The others are gone, so nobody knows that they were told nothing.
        held = {office.accounting, OUTSIDE_WORDS, PRIVATE_WORDS}
        assert await run_entries(db, _ids() | {run_id}) == held
        assert set(await whose_runs(db, _ids() | {run_id})) == {run_id}
