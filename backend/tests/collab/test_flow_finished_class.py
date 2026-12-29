"""Why a stage failed quotes what its run read, or a run of a stage before it: the notice
that the flow has finished is as sensitive as those, on messengers and in a push."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.channels.replies import classification_of_flow
from oc8.collab import flow_agent_stage
from oc8.config import get_settings
from oc8.data_rights.touched import note_knowledge
from oc8.notifications import push, service
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from tests.collab.test_flow_agent_stage import _reload, _stage_run, _start_one
from tests.conftest import AppSessionFactory
from tests.runtime.test_messenger_reply_and_knowledge import _Embeds, _Known, _searches

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

OWES = "Carl owes 4,200 EUR."


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []

    async def send_one(_sub: Any, payload: dict[str, Any]) -> None:
        payloads.append(payload)

    monkeypatch.setattr(push, "_send_one", send_one)
    for key in ("vapid_public_key", "vapid_private_key"):
        monkeypatch.setattr(get_settings(), key, "x")
    return payloads


async def _drain() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


async def _nothing(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
    return None


async def _restricted(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
    await note_knowledge(db, await db.get_one(m.AgentRun, run_id), "restricted")


@pytest.mark.parametrize(
    ("reads", "ceiling", "quoted"),
    [
        pytest.param(_nothing, "internal", True, id="nothing"),
        pytest.param(_searches, "internal", False, id="confidential"),
        pytest.param(_searches, "confidential", True, id="confidential, cleared"),
        pytest.param(_restricted, "restricted", False, id="restricted, cleared"),
    ],
)
async def test_the_notice_is_as_sensitive_as_what_the_stage_read(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    pushed: list[dict[str, Any]],
    reads: Any,
    ceiling: str,
    quoted: bool,
) -> None:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _Embeds())
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _Embeds())
    agent, starter, flow_run = await _start_one(app_session)
    world = _Known(app_session, monkeypatch)
    world.channel.ceiling = ceiling
    world.tenant, world.agent, world.member = agent.tenant_id, agent.id, starter.id
    await world.links("anna")
    await world.knows(source="confidential")
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.PushSubscription(
                tenant_id=agent.tenant_id,
                member_id=starter.id,
                endpoint="https://push.example.com/v1/1",
                p256dh="p",
                auth="a",
            )
        )

    class _Fails:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            await reads(db, kw["agent"], kw["run_id"])
            raise RuntimeError(OWES)

    stage_run = await _stage_run(app_session, flow_run, "rate")
    await execute_run(
        RunMessage(
            run_id=str(stage_run.id),
            tenant_id=str(agent.tenant_id),
            entry_id="0-0",
            redelivered=False,
        ),
        runtime=_Fails(),
    )
    await flow_agent_stage.wait_idle()
    await _drain()
    done = await _reload(app_session, flow_run)
    assert done.status == "failed" and OWES in done.context["stages"]["rate"]["error"]
    [(account, said)] = world.said
    assert account == "anna" and "Deals" in said
    assert (OWES in said) is quoted
    assert quoted or said.endswith("Die Stufe 'rate' ist fehlgeschlagen.")
    [payload] = [one for one in pushed if "Flow" in one["title"]]
    assert "Deals" in payload["title"]
    assert (OWES in payload["body"]) is (reads is _nothing)


async def test_a_stage_told_of_restricted_content_makes_the_flow_restricted(
    app_session: AppSessionFactory,
) -> None:
    _agent, _starter, flow_run = await _start_one(app_session)
    async with app_session(flow_run.tenant_id) as db:
        assert await classification_of_flow(db, flow_run) == "internal"
        run = await db.get_one(m.AgentRun, (await _stage_run(app_session, flow_run, "rate")).id)
        run.context = {**run.context, "contains_restricted": True}
        await db.flush()
        assert await classification_of_flow(db, flow_run) == "restricted"
