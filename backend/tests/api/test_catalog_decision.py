"""Decision models in the model catalog: the ``decision`` capability, the
save-time locality check and the "use for decisions" setting."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.credentials.service import create_credential
from oc8.main import create_app
from tests.conftest import AppSessionFactory

_GENERIC = (
    "local decision models need an endpoint the platform operator has approved "
    "(OC8_DECISION_LOCAL_ENDPOINTS)"
)


def _headers(tenant: uuid.UUID, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="u", role=role)
    return {"Authorization": f"Bearer {token}"}


async def _org(app_session: AppSessionFactory) -> uuid.UUID:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant, slug=f"t-{tenant.hex[:12]}", name="T", tier="standard", region="eu"
            )
        )
    return tenant


async def _settings(app_session: AppSessionFactory, tenant: uuid.UUID) -> dict[str, Any]:
    async with app_session(tenant) as db:
        org = await db.get(m.Organization, tenant)
        assert org is not None
        return dict(org.settings or {})


async def _admin_events(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.scalars(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.action == "decision_model.updated",
                    )
                )
            ).all()
        )


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


_JEV = {"provider": "jev", "model": "jev-latest", "locality": "cloud", "capability": "decision"}


async def test_catalog_decision_model_rules(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    tenant = await _org(app_session)
    h = _headers(tenant)

    # Copilot, chat or Auto: refused.
    for extra in ({"usedByCopilot": True}, {"chatEnabled": True}):
        r = await client.post("/api/v1/models", json={**_JEV, **extra}, headers=h)
        assert r.status_code == 422, r.text
    r = await client.post(
        "/api/v1/models",
        json={
            "provider": "auto",
            "model": "router",
            "capability": "decision",
            "autoTiers": {"fast": str(uuid.uuid4())},
        },
        headers=h,
    )
    assert r.status_code == 422, r.text
    # The capability needs a decision provider, and a decision provider the capability.
    r = await client.post(
        "/api/v1/models",
        json={
            "provider": "ollama",
            "model": "llama3",
            "locality": "local",
            "capability": "decision",
        },
        headers=h,
    )
    assert r.status_code == 422, r.text
    r = await client.post("/api/v1/models", json={**_JEV, "capability": "chat"}, headers=h)
    assert r.status_code == 422, r.text

    # A cloud Jev model with the flag: saved, the organisation points at it.
    r = await client.post("/api/v1/models", json={**_JEV, "usedForDecisions": True}, headers=h)
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["provider"] == "typesafe" and first["capability"] == "decision"
    assert first["chatEnabled"] is False and first["usedByCopilot"] is False
    assert first["usedForDecisions"] is True
    assert (await _settings(app_session, tenant))["decision_model_id"] == first["id"]
    [event] = await _admin_events(app_session, tenant)
    assert event.category == "admin"
    assert event.resource["model_id"] == first["id"]
    assert event.resource["locality"] == "cloud"

    # A decision model is never the first-chat-model Copilot pick.
    r = await client.get("/api/v1/models", headers=h)
    listed = {x["id"]: x for x in r.json()}
    assert listed[first["id"]]["usedForDecisions"] is True

    # A second one with the flag takes it over; clearing the first's flag
    # then changes nothing.
    r = await client.post("/api/v1/models", json={**_JEV, "usedForDecisions": True}, headers=h)
    second = r.json()
    assert (await _settings(app_session, tenant))["decision_model_id"] == second["id"]
    r = await client.patch(
        f"/api/v1/models/{first['id']}", json={**_JEV, "usedForDecisions": False}, headers=h
    )
    assert r.status_code == 200, r.text
    assert (await _settings(app_session, tenant))["decision_model_id"] == second["id"]
    r = await client.patch(
        f"/api/v1/models/{second['id']}", json={**_JEV, "usedForDecisions": False}, headers=h
    )
    assert r.json()["usedForDecisions"] is False
    assert "decision_model_id" not in await _settings(app_session, tenant)
    assert len(await _admin_events(app_session, tenant)) == 3

    # A typesafe model can never be local: its fixed endpoint is public.
    r = await client.patch(
        f"/api/v1/models/{second['id']}", json={**_JEV, "locality": "local"}, headers=h
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == _GENERIC

    # An operator (no model:manage) cannot change it at all, locality included.
    r = await client.patch(
        f"/api/v1/models/{second['id']}",
        json={**_JEV, "locality": "local"},
        headers=_headers(tenant, role="operator"),
    )
    assert r.status_code == 403, r.text


async def test_catalog_decision_model_cannot_leave_decision_while_picked(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    tenant = await _org(app_session)
    h = _headers(tenant)
    r = await client.post("/api/v1/models", json={**_JEV, "usedForDecisions": True}, headers=h)
    model_id = r.json()["id"]
    r = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"provider": "ollama", "model": "llama3", "locality": "local", "capability": "chat"},
        headers=h,
    )
    assert r.status_code == 422, r.text
    # Deleting it clears the setting.
    r = await client.delete(f"/api/v1/models/{model_id}", headers=h)
    assert r.status_code == 204, r.text
    assert "decision_model_id" not in await _settings(app_session, tenant)


async def test_catalog_a_chat_model_cannot_become_a_decision_model(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    tenant = await _org(app_session)
    h = _headers(tenant)
    r = await client.post(
        "/api/v1/models",
        json={"provider": "ollama", "model": "llama3", "locality": "local"},
        headers=h,
    )
    model_id = r.json()["id"]
    r = await client.patch(f"/api/v1/models/{model_id}", json=_JEV, headers=h)
    assert r.status_code == 422, r.text


async def _laya(app_session: AppSessionFactory, tenant: uuid.UUID, base_url: str) -> uuid.UUID:
    async with app_session(tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=tenant,
            name=f"laya {base_url}",
            credential_type="decision_compatible_api_key",
            field_values={"base_url": base_url},
        )
        return cred.id


_LAYA = {"provider": "laya", "model": "laya-auto", "capability": "decision"}


async def test_catalog_local_decision_model_needs_an_approved_private_endpoint(
    app_session: AppSessionFactory, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = config.get_settings()
    tenant = await _org(app_session)
    h = _headers(tenant)
    public = await _laya(app_session, tenant, "http://8.8.8.8:8000")
    private = await _laya(app_session, tenant, "http://10.1.2.3:8000")

    body = {**_LAYA, "locality": "local", "credentialId": str(private)}
    # Nothing approved by the operator: refused, with the generic text.
    monkeypatch.setattr(settings, "decision_local_endpoints", "")
    r = await client.post("/api/v1/models", json=body, headers=h)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == _GENERIC

    monkeypatch.setattr(settings, "decision_local_endpoints", "10.0.0.0/8, 8.8.8.0/24")
    r = await client.post("/api/v1/models", json={**body, "credentialId": str(public)}, headers=h)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == _GENERIC
    assert "8.8.8.8" not in r.text

    r = await client.post("/api/v1/models", json=body, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["locality"] == "local"
    model_id = r.json()["id"]
    [event] = [
        e for e in await _admin_events(app_session, tenant) if e.resource["model_id"] == model_id
    ]
    assert event.resource["locality"] == "local"

    # A cloud self-hosted model must not reach an internal address.
    r = await client.post(
        "/api/v1/models",
        json={**_LAYA, "locality": "cloud", "credentialId": str(private)},
        headers=h,
    )
    assert r.status_code == 422, r.text
    assert "10.1.2.3" not in r.text


async def test_catalog_decision_model_refuses_a_login_in_the_base_url(
    app_session: AppSessionFactory, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.get_settings(), "decision_local_endpoints", "10.0.0.0/8")
    tenant = await _org(app_session)
    cred = await _laya(app_session, tenant, "http://user:pw@10.1.2.3:8000")
    r = await client.post(
        "/api/v1/models",
        json={**_LAYA, "locality": "local", "credentialId": str(cred)},
        headers=_headers(tenant),
    )
    assert r.status_code == 422, r.text
    assert "login" in r.json()["detail"]
    assert "pw" not in r.text


async def test_catalog_providers_list_decision_providers(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    tenant = await _org(app_session)
    r = await client.get("/api/v1/models/providers", headers=_headers(tenant))
    decision = {p["canonical"]: p for p in r.json() if p.get("decision")}
    assert set(decision) == {"typesafe", "decision_compatible"}
    assert decision["decision_compatible"]["selfHosted"] is True
    assert all(p["locality"] == "cloud" for p in decision.values())


async def test_catalog_used_for_decisions_on_a_chat_model_is_refused(
    app_session: AppSessionFactory, client: AsyncClient
) -> None:
    tenant = await _org(app_session)
    r = await client.post(
        "/api/v1/models",
        json={
            "provider": "ollama",
            "model": "llama3",
            "locality": "local",
            "usedForDecisions": True,
        },
        headers=_headers(tenant),
    )
    assert r.status_code == 422, r.text
    assert "decision" in r.json()["detail"]


async def test_catalog_refuses_a_credential_of_the_wrong_kind(
    app_session: AppSessionFactory, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.get_settings(), "decision_local_endpoints", "")
    tenant = await _org(app_session)
    h = _headers(tenant)
    laya = await _laya(app_session, tenant, "https://laya.example.com")
    # A decision model bound to another provider's credential type.
    r = await client.post("/api/v1/models", json={**_JEV, "credentialId": str(laya)}, headers=h)
    assert r.status_code == 422, r.text
    assert "credential" in r.json()["detail"]
    # A chat model bound to a decision provider's credential.
    r = await client.post(
        "/api/v1/models",
        json={"provider": "openai_compatible", "model": "m", "credentialId": str(laya)},
        headers=h,
    )
    assert r.status_code == 422, r.text
    assert "credential" in r.json()["detail"]
    # Also on update.
    r = await client.post(
        "/api/v1/models",
        json={"provider": "ollama", "model": "llama3", "locality": "local"},
        headers=h,
    )
    model_id = r.json()["id"]
    r = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"provider": "openai_compatible", "model": "m", "credentialId": str(laya)},
        headers=h,
    )
    assert r.status_code == 422, r.text
