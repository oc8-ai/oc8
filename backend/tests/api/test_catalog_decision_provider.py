"""A chat or agent model cannot name a decision provider.

Decision providers answer typed questions and never chat. Until a model can
carry the decision capability (decision models plan, Task 4), every attempt to
save one through the chat model catalog is refused.
"""

from __future__ import annotations

import uuid

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.auth import get_identity_provider
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app

_MODEL = {"provider": "ollama", "model": "llama3.1:8b", "locality": "local"}


def _headers() -> dict[str, str]:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    token = get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("provider", ["jev", "typesafe", "laya", "decision_compatible", " JEV "])
async def test_a_chat_model_cannot_name_a_decision_provider(provider: str) -> None:
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = _headers()
            body = {"provider": provider, "model": "jev-latest", "locality": "cloud"}
            r = await client.post("/api/v1/models", json=body, headers=headers)
            assert r.status_code == 422, r.text
            assert "decision provider" in r.json()["detail"]

            r = await client.post("/api/v1/models", json=_MODEL, headers=headers)
            assert r.status_code == 201, r.text
            model_id = r.json()["id"]
            r = await client.patch(f"/api/v1/models/{model_id}", json=body, headers=headers)
            assert r.status_code == 422, r.text
            assert "decision provider" in r.json()["detail"]
