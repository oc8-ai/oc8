"""A stop on its way (`Wird gestoppt …`) is read from the run_cancellation row,
so a reload or another viewer sees it too: the run detail (Live Log), the Live
timeline and a chat's active runs carry `stopRequestedAt` / `forceRequested`
while the run has not ended, and the stop answers carry the FIRST request's
time, from which the UI counts down to `Stopp erzwingen`."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager

from oc8 import models as m
from oc8.main import create_app
from tests.api.test_chat_live_api import _agent
from tests.api.test_chat_live_api import _h as _live_h
from tests.api.test_run_inputs_api import _client, _h, _run
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_AT = dt.datetime(2026, 12, 11, 9, 0, tzinfo=dt.UTC)


async def _cancel(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, *, force: bool = False
) -> None:
    async with app_session(tenant) as db:
        db.add(m.RunCancellation(tenant_id=tenant, run_id=run_id, requested_at=_AT, force=force))


def _when(value: Any) -> dt.datetime:
    return dt.datetime.fromisoformat(str(value))


async def test_the_stop_answers_and_the_run_carry_the_first_request(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    run_id = await _run(app_session, tenant, operator="alice")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        before = await c.get(f"/api/v1/runs/{run_id}", headers=_h(tenant, "alice"))
        assert before.status_code == 200, before.text
        assert (before.json()["stopRequestedAt"], before.json()["forceRequested"]) == (None, False)

        first = await c.post(f"/api/v1/runs/{run_id}/stop", headers=_h(tenant, "alice"))
        assert first.status_code == 202, first.text
        assert first.json()["stopping"] is True
        asked = first.json()["stopRequestedAt"]
        assert asked is not None and first.json()["forceRequested"] is False

        run = (await c.get(f"/api/v1/runs/{run_id}", headers=_h(tenant, "alice"))).json()
        assert _when(run["stopRequestedAt"]) == _when(asked)

        forced = await c.post(
            f"/api/v1/runs/{run_id}/cancel", json={"force": True}, headers=_h(tenant, "alice")
        )
        assert forced.status_code == 200, forced.text
        # Forcing keeps the first request's time: the wait is not reset.
        assert _when(forced.json()["stopRequestedAt"]) == _when(asked)
        assert forced.json()["forceRequested"] is True


async def test_the_live_timeline_shows_a_stop_on_its_way(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with app_session(tenant) as db:
        going = m.AgentRun(tenant_id=tenant, agent_id=agent_id, source="cron", state="running")
        ended = m.AgentRun(tenant_id=tenant, agent_id=agent_id, source="cron", state="interrupted")
        db.add_all([going, ended])
        await db.flush()
        going_id, ended_id = going.id, ended.id
    await _cancel(app_session, tenant, going_id, force=True)
    await _cancel(app_session, tenant, ended_id)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (
            await c.get(
                f"/api/v1/agents/{agent_id}/live", headers=_live_h(tenant, "aud", "auditor")
            )
        ).json()
    runs = {i["run"]["id"]: i["run"] for i in body["items"] if i["run"]}
    assert _when(runs[str(going_id)]["stopRequestedAt"]) == _AT
    assert runs[str(going_id)]["forceRequested"] is True
    # An ended run is not "being stopped" any more.
    assert runs[str(ended_id)]["stopRequestedAt"] is None


async def test_a_chats_active_run_shows_a_stop_on_its_way(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        created = await c.post(
            "/api/v1/chat/sessions",
            json={"agentId": str(agent_id)},
            headers=_h(tenant, "op"),
        )
        assert created.status_code in (200, 201), created.text
        sid = created.json()["id"]
        async with app_session(tenant) as db:
            run = m.AgentRun(
                tenant_id=tenant,
                agent_id=agent_id,
                source="chat",
                state="running",
                context={"chat_session_id": sid},
            )
            db.add(run)
            await db.flush()
            run_id = run.id
        await _cancel(app_session, tenant, run_id)
        detail = (await c.get(f"/api/v1/chat/sessions/{sid}", headers=_h(tenant, "op"))).json()
    [active] = detail["activeRuns"]
    assert active["runId"] == str(run_id)
    assert _when(active["stopRequestedAt"]) == _AT and active["forceRequested"] is False
