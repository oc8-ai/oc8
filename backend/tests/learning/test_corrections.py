"""A person correcting an agent's answer in chat (`oc8.learning.corrections`).

A message right after an answer that reads like a correction ("Nein, bitte
Netto-Preise") is checked by a cheap model in the background; once confirmed,
it is a `chat_correction` outcome on the run that wrote the answer. Anything
that does not look like one never reaches a model, and every learning model
call is gated (`oc8.learning.calls`): the switches, the budgets, the daily cap
per agent, and the agent's locality.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.learning import calls
from oc8.learning.corrections import confirm_correction, looks_like_correction
from oc8.metering import set_budget
from oc8.metering.usage import record_usage
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import copilot_seat
from tests.learning.helpers import FakeComplete, Jobs, agent_with_run, answer

pytestmark = pytest.mark.asyncio


# -- the pattern ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Nein, bitte Netto-Preise",
        "nein. Ich meinte die Rechnung von März",
        "Das ist falsch",
        "Die Summe stimmt nicht.",
        "Nicht so, bitte als Tabelle",
        "Mach das anders: kürzer",
        "Bitte nimm stattdessen den Lieferanten B",
        "No, use the net prices",
        "That's wrong.",
        "that\u2019s not what I asked for",
        "Use the March invoice instead",
        "This is incorrect, the total is 120",
    ],
)
async def test_a_correction_is_recognised(text: str) -> None:
    assert looks_like_correction(text)


@pytest.mark.parametrize(
    "text",
    [
        "Danke!",
        "Kein Problem",
        "Danke, nein danke",
        "Nein danke",
        "nein, danke!",
        "Das ist nicht so wichtig",
        "Nicht so schlimm",
        "Die Falschparker-Liste bitte",
        "Super, passt so",
        "No problem",
        "No worries, thanks",
        "no thanks",
        "Know what? Great job",
        "Kannst du noch die Rechnung von März holen?",
        "",
        "   ",
    ],
)
async def test_no_correction_is_seen_where_there_is_none(text: str) -> None:
    assert not looks_like_correction(text)


# -- in a chat --------------------------------------------------------------------


async def _send(app_session: AppSessionFactory, tenant: uuid.UUID, seat: Any, text: str) -> Any:
    from oc8.chat.service import send_message

    async with app_session(tenant) as db:
        session = await db.get(m.ChatSession, seat.session_id)
        assert session is not None
        _msg, run = await send_message(
            db,
            session=session,
            tenant_id=tenant,
            message=text,
            originating_operator=seat.subject,
            author_member_id=seat.member_id,
        )
        assert run is not None
        return run.id


async def _answer(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, text: str
) -> None:
    from oc8.chat.service import record_assistant_reply

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "done"
        run.context = {**(run.context or {}), "output": text}
        await record_assistant_reply(db, run=run, output=text)


async def _outcomes(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.RunOutcome]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(m.RunOutcome))).scalars())


async def _answered_seat(app_session: AppSessionFactory) -> tuple[uuid.UUID, Any, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        seat = await copilot_seat(db, tenant, "alice")
    with patch("oc8.runtime.intake.publish_run"):
        first = await _send(app_session, tenant, seat, "Mach mir ein Angebot für Kunde A")
    await _answer(app_session, tenant, first, "Hier ist das Angebot mit Brutto-Preisen.")
    return tenant, seat, first


async def test_a_confirmed_correction_is_a_bad_outcome_on_the_previous_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, seat, first = await _answered_seat(app_session)
    jobs = Jobs()
    complete = FakeComplete(answer("yes"))
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.learning.calls.complete_with_fallback", complete),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Nein, bitte Netto-Preise")
        # Never on the message's path: checked in the background.
        assert len(jobs.jobs) == 1
        assert complete.calls == []
        await jobs.run_all()

    [row] = await _outcomes(app_session, tenant)
    assert (row.run_id, row.kind, row.verdict) == (first, "chat_correction", "bad")
    assert row.detail == "Nein, bitte Netto-Preise"
    assert row.actor_member_id == seat.member_id
    # One model call, the person's words and the answer fenced as data.
    [call] = complete.calls
    prompt = str(call["messages"][-1].content)
    assert "Nein, bitte Netto-Preise" in prompt and "nonce=" in prompt
    # Metered as learning, for the agent's tenant and department, for no member.
    async with app_session(tenant) as db:
        [usage] = list(
            (
                await db.execute(
                    select(m.TokenUsageRecord).where(m.TokenUsageRecord.purpose == "learning")
                )
            ).scalars()
        )
        agent = await db.get(m.Agent, usage.agent_id)
    assert usage.member_id is None
    assert agent is not None and usage.department_id == agent.department_id


async def test_an_unconfirmed_correction_records_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, seat, _first = await _answered_seat(app_session)
    jobs = Jobs()
    complete = FakeComplete(answer("no"))
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.learning.calls.complete_with_fallback", complete),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Nein, bitte Netto-Preise")
        await jobs.run_all()
    assert len(complete.calls) == 1
    assert await _outcomes(app_session, tenant) == []


async def test_a_thank_you_never_reaches_a_model(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, seat, _first = await _answered_seat(app_session)
    jobs = Jobs()
    complete = FakeComplete(answer("yes"))
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.learning.calls.complete_with_fallback", complete),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Danke!")
        await jobs.run_all()
    assert jobs.jobs == [] and complete.calls == []
    assert await _outcomes(app_session, tenant) == []


async def test_a_first_message_corrects_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        seat = await copilot_seat(db, tenant, "alice")
    jobs = Jobs()
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Nein, das ist falsch")
    assert jobs.jobs == []


async def test_a_temporary_chat_is_never_checked(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, seat, _first = await _answered_seat(app_session)
    async with app_session(tenant) as db:
        session = await db.get(m.ChatSession, seat.session_id)
        assert session is not None
        session.temporary = True
    jobs = Jobs()
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Nein, bitte Netto-Preise")
    assert jobs.jobs == []


async def test_a_failing_check_never_reaches_the_person(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, seat, _first = await _answered_seat(app_session)
    jobs = Jobs()
    with (
        patch("oc8.learning.background._spawn", jobs),
        patch("oc8.learning.calls.complete_with_fallback", FakeComplete(RuntimeError("down"))),
        patch("oc8.runtime.intake.publish_run"),
    ):
        await _send(app_session, tenant, seat, "Nein, bitte Netto-Preise")
        await jobs.run_all()
    assert await _outcomes(app_session, tenant) == []


# -- the gates of a learning model call ------------------------------------------


async def _confirm(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, complete: FakeComplete
) -> bool:
    with patch("oc8.learning.calls.complete_with_fallback", complete):
        async with app_session(tenant) as db:
            run = await db.get(m.AgentRun, run_id)
            assert run is not None
            return await confirm_correction(db, run=run, user_text="Nein, bitte Netto-Preise")


async def test_confirming_counts_toward_the_daily_cap(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id = await agent_with_run(app_session)
    complete = FakeComplete(answer("yes"))
    for _ in range(calls.LEARNING_DAILY_CAP):
        assert await _confirm(app_session, tenant, run_id, complete)
    assert len(complete.calls) == calls.LEARNING_DAILY_CAP
    # The cap is exhausted: no model call, no correction.
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert len(complete.calls) == calls.LEARNING_DAILY_CAP


async def test_charging_stops_at_the_cap(app_session: AppSessionFactory) -> None:
    tenant, agent_id, _run = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        taken = [await calls.charge_learning_call(db, agent=agent) for _ in range(25)]
    assert taken == [True] * calls.LEARNING_DAILY_CAP + [False] * 5


async def test_a_stopped_tenant_budget_makes_no_model_call(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent, run_id = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        await set_budget(
            db, tenant_id=tenant, department_id=None, soft_limit_tokens=None, hard_limit_tokens=10
        )
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=uuid.uuid4(),
            provider="p",
            model="m",
            tokens_in=20,
            tokens_out=20,
        )
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_stopped_department_budget_makes_no_model_call(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id, run_id = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await set_budget(
            db,
            tenant_id=tenant,
            department_id=agent.department_id,
            soft_limit_tokens=None,
            hard_limit_tokens=10,
        )
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=uuid.uuid4(),
            provider="p",
            model="m",
            tokens_in=20,
            tokens_out=20,
            agent_id=agent.id,
            department_id=agent.department_id,
        )
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_local_agent_without_a_local_model_makes_no_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deployment's default model is a cloud one, the agent runs locally.
    monkeypatch.setattr(get_settings(), "default_model_provider", "openai")
    tenant, _agent, run_id = await agent_with_run(app_session, presentation={"provider": "ollama"})
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_run_that_read_restricted_data_is_never_sent_to_a_cloud_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "default_model_provider", "openai")
    tenant, _agent, run_id = await agent_with_run(
        app_session, context={"task": "t", "output": "o", "contains_restricted": True}
    )
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_local_agent_asks_its_local_model_with_cloud_refused(
    app_session: AppSessionFactory,
) -> None:
    # Default provider is ollama here: the agent is local and so is the call.
    tenant, _agent, run_id = await agent_with_run(app_session)
    complete = FakeComplete(answer("yes"))
    assert await _confirm(app_session, tenant, run_id, complete)
    [call] = complete.calls
    assert call["contains_restricted"] is True
    assert call["no_config_provider"] == "ollama"


async def test_an_agent_switched_off_learns_nothing(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id = await agent_with_run(app_session)
    complete = FakeComplete(answer("yes"))
    with patch("oc8.learning.calls.learning_switched_on", AsyncMock(return_value=False)):
        assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_tenant_switched_off_learns_nothing(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t-{tenant.hex[:12]}",
                name="T",
                settings={calls.LEARNING_TENANT_SETTING: False},
            )
        )
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []


async def test_a_rehearsal_is_never_checked(app_session: AppSessionFactory) -> None:
    tenant, _agent, run_id = await agent_with_run(app_session, source="rehearsal")
    complete = FakeComplete(answer("yes"))
    assert not await _confirm(app_session, tenant, run_id, complete)
    assert complete.calls == []
