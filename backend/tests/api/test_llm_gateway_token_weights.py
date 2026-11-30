"""The gateway books a streamed call on the model that answered it.

A stream that fell over to another model of the chain used to be booked on
the first one: the wrong model on the usage record, and -- with token weights
-- a heavy model counted at the weight of a light one."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.metering import set_model_token_weights
from oc8.modelrouter.types import CompletionChunk, Usage
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_weights() -> Iterator[None]:
    set_model_token_weights(None)
    yield
    set_model_token_weights(None)


class _FailingFirstRouter:
    """`model-a` is down; any other model streams an answer, each chunk
    stamped with the model that sent it, as `ModelRouter.stream` stamps it."""

    def stream(self, req: Any) -> AsyncIterator[CompletionChunk]:
        async def chunks() -> AsyncIterator[CompletionChunk]:
            if req.model == "model-a":
                request = httpx.Request("POST", "https://example.test/v1/chat/completions")
                raise httpx.HTTPStatusError(
                    "error", request=request, response=httpx.Response(503, request=request)
                )
            yield CompletionChunk(text="ok", provider=req.provider, model=req.model)
            yield CompletionChunk(
                stop_reason="stop",
                usage=Usage(tokens_in=100, tokens_out=50),
                provider=req.provider,
                model=req.model,
            )

        return chunks()


async def _agent_with_fallback(db: Any, tenant: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    dept = m.Department(tenant_id=tenant, name="Sales", frame={})
    db.add(dept)
    fallback = m.ModelConfig(
        tenant_id=tenant, provider="provider-b", model="model-b", locality="local", params={}
    )
    db.add(fallback)
    await db.flush()
    primary = m.ModelConfig(
        tenant_id=tenant,
        provider="provider-a",
        model="model-a",
        locality="local",
        params={},
        fallbacks=[str(fallback.id)],
    )
    db.add(primary)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Agent",
        status="running",
        narrowing={},
        definition={},
        presentation={},
        model_config_id=primary.id,
    )
    db.add(agent)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant, agent_id=agent.id, state=RunState.RUNNING.value, context={"task": "x"}
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id


_SURFACES: dict[str, dict[str, Any]] = {
    "/llm/v1/chat/completions": {"messages": [{"role": "user", "content": "hi"}]},
    "/llm/v1/messages": {"max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
    "/llm/v1/responses": {"input": "hi"},
}


@pytest.mark.parametrize("path", list(_SURFACES))
async def test_a_stream_that_fell_back_is_booked_on_the_model_that_answered(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    set_model_token_weights({"model-b": 3})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _agent_with_fallback(db, tenant)
    monkeypatch.setattr("oc8.api.llm_gateway.get_model_router", _FailingFirstRouter)
    token = get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            async with c.stream(
                "POST",
                path,
                json={"model": "x", "stream": True, **_SURFACES[path]},
                headers={"Authorization": f"Bearer {token}"},
            ) as r:
                assert r.status_code == 200
                body = "".join([ln async for ln in r.aiter_lines()])
    assert "ok" in body
    async with app_session(tenant) as db:
        row = (
            await db.execute(
                select(m.TokenUsageRecord).where(m.TokenUsageRecord.tenant_id == tenant)
            )
        ).scalar_one()
    assert (row.provider, row.model) == ("provider-b", "model-b")
    assert (row.tokens_in, row.tokens_out) == (300, 150)
    assert (row.raw_tokens_in, row.raw_tokens_out) == (100, 50)
