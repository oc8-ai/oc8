"""Publishing a new version of a flow a trigger starts unattended: none of
its agents may sign in with a personal ChatGPT subscription (manual-only
guard, `modelrouter.subscription_guard`). A flow without an enabled trigger
publishes as before."""

from __future__ import annotations

import base64
import uuid

import pytest

from oc8 import models as m
from oc8.credentials.service import create_credential
from tests.api.test_flow_agent_stages_api import _agent_stage, _h, _http, _spec, _world
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


async def test_a_triggered_flow_cannot_publish_a_subscription_agent(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", world.agent))
    async with _http() as client:
        first = await client.post("/api/v1/flows", json={"spec": spec}, headers=_h(world, "root"))
        assert first.status_code == 201, first.text
        flow_id = first.json()["flowId"]
        async with app_session(world.tenant) as db:
            cred = await create_credential(
                db,
                tenant_id=world.tenant,
                name=f"cg-{uuid.uuid4().hex[:8]}",
                credential_type="openai_chatgpt_subscription",
                field_values={"oauth_connection_id": str(uuid.uuid4())},
            )
            mc = m.ModelConfig(
                tenant_id=world.tenant,
                provider="openai_chatgpt",
                model="gpt-5",
                credential_id=cred.id,
            )
            db.add(mc)
            await db.flush()
            agent = await db.get(m.Agent, world.agent)
            assert agent is not None
            agent.model_config_id = mc.id
        # Without a trigger, a person starts it: publishing is fine.
        untriggered = await client.post(
            "/api/v1/flows",
            json={"spec": {**spec, "version": "1.0.1"}, "flowId": flow_id},
            headers=_h(world, "root"),
        )
        assert untriggered.status_code == 201, untriggered.text
        async with app_session(world.tenant) as db:
            db.add(
                m.Trigger(
                    tenant_id=world.tenant,
                    flow_id=uuid.UUID(flow_id),
                    kind="cron",
                    cron_expression="0 * * * *",
                )
            )
        triggered = await client.post(
            "/api/v1/flows",
            json={"spec": {**spec, "version": "1.0.2"}, "flowId": flow_id},
            headers=_h(world, "root"),
        )
    assert triggered.status_code == 422, triggered.text
    assert "subscription" in triggered.json()["detail"]
