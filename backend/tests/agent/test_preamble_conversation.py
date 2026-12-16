"""A run started for a conversation (`context["conversation"]`) reads the
conversation so far above its task, built when the run starts, not when it
was queued: a message logged in between is in it."""

from __future__ import annotations

import uuid

import pytest
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.conversations.log import ConversationRef, record
from oc8.runtime.intake import enqueue_run
from oc8.runtime.queue import RunQueue

pytestmark = pytest.mark.asyncio

SOURCE = "whatsapp"
KEY = "4915112345678"


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


async def _agent_and_login(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Sina",
            status="idle",
            definition={},
            presentation={},
        )
        cred = m.Credential(tenant_id=tenant, name="wa", credential_type="whatsapp_cloud")
        db.add_all([agent, cred])
        await db.flush()
        return agent.id, cred.id


async def _log(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    login_id: uuid.UUID,
    text: str,
    external_id: str,
) -> None:
    async with app_session(tenant) as db:
        await record(
            db,
            tenant_id=tenant,
            source=SOURCE,
            login_id=login_id,
            ref=ConversationRef(key=KEY, text=text, external_id=external_id),
            direction="in",
        )


async def _enqueue(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    context: dict[str, object],
) -> uuid.UUID:
    async with app_session(tenant) as db:
        run, _created = await enqueue_run(
            db, tenant_id=tenant, agent_id=agent_id, context=context, source="event"
        )
        return run.id


async def _final_message(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID
) -> str:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        pre = await build_run_preamble(
            db,
            agent=agent,
            tenant_id=tenant,
            task_text=str(run.context["task"]),
            frame={},
            model_locality="cloud",
            caps=ModelCaps(),
            max_steps=40,
            run_id=run_id,
        )
    last = pre.messages[-1]
    assert last.role == "user" and isinstance(last.content, str)
    return last.content


async def test_preamble_includes_history_built_at_run_start(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    agent_id, login_id = await _agent_and_login(app_session, tenant)
    await _log(app_session, tenant, login_id, "Wo ist meine Bestellung?", "wamid.1")
    run_id = await _enqueue(
        app_session,
        tenant,
        agent_id,
        {
            "task": "Answer the customer.",
            "conversation": {"source": SOURCE, "login_id": str(login_id), "key": KEY},
        },
    )
    # Logged after the run was queued, before it starts: folded into it.
    await _log(app_session, tenant, login_id, "Nummer 4711", "wamid.2")
    # Another conversation of the same login stays out.
    async with app_session(tenant) as db:
        await record(
            db,
            tenant_id=tenant,
            source=SOURCE,
            login_id=login_id,
            ref=ConversationRef(key="4917700000000", text="someone else", external_id="w.x"),
            direction="in",
        )

    final = await _final_message(app_session, tenant, agent_id, run_id)

    assert final.startswith("--- Conversation so far ")
    assert final.endswith("Answer the customer.")
    # The triggering message is in the history once, oldest first.
    assert final.count('"Wo ist meine Bestellung?"') == 1
    assert final.index('"Wo ist meine Bestellung?"') < final.index('"Nummer 4711"')
    assert final.index('"Nummer 4711"') < final.index("--- end of conversation")
    assert final.index("--- end of conversation") < final.index("Answer the customer.")
    assert "someone else" not in final


async def test_preamble_without_conversation_unchanged(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id, login_id = await _agent_and_login(app_session, tenant)
    await _log(app_session, tenant, login_id, "Hallo", "wamid.1")
    run_id = await _enqueue(app_session, tenant, agent_id, {"task": "Do the thing."})

    assert await _final_message(app_session, tenant, agent_id, run_id) == "Do the thing."


async def test_a_conversation_with_nothing_logged_adds_no_block(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    agent_id, login_id = await _agent_and_login(app_session, tenant)
    run_id = await _enqueue(
        app_session,
        tenant,
        agent_id,
        {
            "task": "Answer the customer.",
            "conversation": {"source": SOURCE, "login_id": str(login_id), "key": KEY},
        },
    )

    assert await _final_message(app_session, tenant, agent_id, run_id) == "Answer the customer."


async def test_an_unreadable_conversation_reference_never_fails_the_run(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    agent_id, _login_id = await _agent_and_login(app_session, tenant)
    run_id = await _enqueue(
        app_session,
        tenant,
        agent_id,
        {"task": "Answer.", "conversation": {"source": SOURCE, "login_id": "nope", "key": KEY}},
    )

    assert await _final_message(app_session, tenant, agent_id, run_id) == "Answer."
