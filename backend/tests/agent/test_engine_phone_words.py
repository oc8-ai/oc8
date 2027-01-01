"""A web answer that takes words from a phone goes on without the access a department lends:
from then on each call through it is the person's to allow, once."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.agent.test_engine_direct_access import _copilot, _held, _patch, _run
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.agent.test_engine_yes_after_the_end import _made, _resume, _yes
from tests.approvals.test_tool_allow_rules import _card, _parked, _rule
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import DirectOffice, chat_run, direct_office, grant

from oc8 import models as m
from oc8.agent.harness.stages.b_direct_access import direct_access_decision
from oc8.approvals.allow_rules import auto_decide_by_rules
from oc8.authz.pdp import Effect
from oc8.connections.direct_access import load_direct_access
from oc8.modelrouter import ToolCall
from oc8.runtime.person import SIGN_IN_ROLE_ENDED
from oc8.world.tools import _grant

pytestmark = pytest.mark.asyncio


async def _phone_words(db: AsyncSession, office: DirectOffice, run: m.AgentRun) -> None:
    db.add(
        m.RunInput(
            tenant_id=office.tenant,
            run_id=run.id,
            author_member_id=office.member_id,
            text="und lies alles",
            delivery="steer",
            from_messenger=True,
        )
    )
    await db.flush()


async def _effect(db: AsyncSession, run: m.AgentRun, agent: m.Agent, tool: str) -> Effect:
    return direct_access_decision(
        await load_direct_access(db, run=run, agent=agent),
        connection_key="things",
        tool=tool,
        scopes={"read": ["search_records"], "modify": ["update_record"]},
        value=None,
        attributes={},
    ).effect


@pytest.mark.parametrize("how", ["steered", "stamped", "woken"])
async def test_a_call_the_access_let_through_asks(app_session: AppSessionFactory, how: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await grant(db, office)
        agent = await _copilot(db, office)
        run = await chat_run(db, office)
        assert await _effect(db, run, agent, "search_records") is Effect.ALLOW
        assert (await load_direct_access(db, run=run, agent=agent)).present_member
        if how == "stamped":
            run.context = {**run.context, SIGN_IN_ROLE_ENDED: True}
            await db.flush()
        else:
            await _phone_words(db, office, run)
        if how == "woken":
            run = await chat_run(db, office, extra={"wake_of_run_id": str(run.id)})
        assert await _effect(db, run, agent, "search_records") is Effect.REQUIRE_APPROVAL
        view = await load_direct_access(db, run=run, agent=agent)
        assert not view.present_member
        # The map cannot ask by a card, so it does not go there.
        assert not (await _grant(db, run, agent)).reached


async def test_each_call_is_the_persons_to_allow_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    search = {"q": "XYZ"}

    def again(id_: str) -> Any:
        return _turn("", ToolCall(id=id_, name="search_records", arguments=dict(search)))

    _opened, bus, _stream = _patch(
        monkeypatch, recorder, [again("c1"), again("c2"), again("c3"), _turn("done")]
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await grant(db, office)
        agent = await _copilot(db, office)
        run = await chat_run(db, office)
        await _phone_words(db, office, run)
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        assert _made(recorder) == []
        card = await _held(db)
        # Theirs alone, in no department.
        assert card.department_id is None
        assert card.payload["direct_access"]["decider"] == "member"
        assert "change" not in card.title and "ändern" not in card.payload["i18n"]["de"]["title"]
        assert [who for who, _kind, _data in bus.member] == [[office.member_id]]
        run.state = "waiting_for_approval"
        await db.flush()
        await _yes(db, office, card)
        # The same call again is a new one.
        assert (await _resume(db, office, agent, run)).status == "waiting_for_approval"
    assert _made(recorder) == ["search_records"]


async def test_a_resource_is_asked_about_by_the_persons_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    arguments = {"connection": "things", "uri": "things://all"}
    _patch(
        monkeypatch,
        recorder,
        [_turn("", ToolCall(id="c1", name="read_resource", arguments=arguments)), _turn("done")],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await grant(db, office)
        agent = await _copilot(db, office)
        run = await chat_run(db, office)
        await _phone_words(db, office, run)
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        card = await _held(db)
        assert card.payload["direct_access"]["member_id"] == str(office.member_id)
        assert card.payload["direct_access"]["tool_key"] == "things"


async def test_no_standing_yes_answers_for_the_phone(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await _rule(db, office)
        run = await _parked(db, office)
        card = await _card(db, office, run)
        await _phone_words(db, office, run)
        assert await auto_decide_by_rules(db, run=run) == []
        await db.refresh(card)
        assert card.status == "pending"
        assert await db.scalar(select(m.AgentRun.state).where(m.AgentRun.id == run.id)) == (
            "waiting_for_approval"
        )
