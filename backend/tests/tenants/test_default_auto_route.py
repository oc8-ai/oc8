"""POST /admin/tenants/{tenant_id}/default-auto: the service route a
deployment calls to re-apply its default Auto tiers to one organisation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.main import create_app
from oc8.modelrouter.auto_defaults import AutoTierDefaults, set_default_auto_tiers
from oc8.modelrouter.auto_router import AUTO_PROVIDER, tier_map
from oc8.tenants.provision import create_tenant
from tests.conftest import AppSessionFactory

# The defaults, the provider double and the fixtures of the seam's own tests.
from tests.modelrouter.test_auto_defaults import (  # noqa: F401
    _DEFAULTS,
    _no_provider_left_behind,
    _platform_keys,
    _register,
)
from tests.tenants.conftest import OwnerSessionFactory

_TOKEN = "service-secret"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
_CHANGED = AutoTierDefaults(
    tiers={**_DEFAULTS.tiers, "fast": replace(_DEFAULTS.tiers["fast"], model="model-fast-2")}
)


@pytest.fixture(autouse=True)
def _service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "tenant_provisioning_token", _TOKEN, raising=False)


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _tenant(owner_session: OwnerSessionFactory) -> uuid.UUID:
    """A new organisation, created while no provider is registered: it has
    no Auto model."""
    set_default_auto_tiers(None)
    async with owner_session() as db:
        created = await create_tenant(db, slug=f"org-{uuid.uuid4().hex[:10]}", name="Org")
    return created.tenant_id


async def _auto(app_session: AppSessionFactory, tenant: uuid.UUID) -> m.ModelConfig | None:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.ModelConfig).where(
                m.ModelConfig.tenant_id == tenant, m.ModelConfig.provider == AUTO_PROVIDER
            )
        )
        return rows.scalar_one_or_none()


async def test_each_result_is_reported_and_committed(
    owner_session: OwnerSessionFactory, app_session: AppSessionFactory
) -> None:
    tenant = await _tenant(owner_session)
    url = f"/admin/tenants/{tenant}/default-auto"
    async with _http() as http:
        r = await http.post(url, headers=_AUTH)
        assert (r.status_code, r.json()) == (
            200,
            {"result": "skipped", "reason": "provider_missing"},
        )
        assert await _auto(app_session, tenant) is None

        _register(_DEFAULTS)
        r = await http.post(url, headers=_AUTH)
        assert (r.status_code, r.json()) == (200, {"result": "created", "reason": None})
        created = await _auto(app_session, tenant)
        assert created is not None

        r = await http.post(url, headers=_AUTH)
        assert (r.status_code, r.json()) == (200, {"result": "unchanged", "reason": None})

        _register(_CHANGED)
        r = await http.post(url, headers=_AUTH)
        assert (r.status_code, r.json()) == (200, {"result": "updated", "reason": None})
        updated = await _auto(app_session, tenant)
        assert updated is not None and updated.id == created.id
        assert tier_map(updated)["fast"] != tier_map(created)["fast"]


async def test_an_unknown_tenant_is_not_found(owner_session: OwnerSessionFactory) -> None:
    asked = _register(_DEFAULTS)
    async with _http() as http:
        r = await http.post(f"/admin/tenants/{uuid.uuid4()}/default-auto", headers=_AUTH)
    assert r.status_code == 404, r.text
    assert asked == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": _TOKEN},
        {"Authorization": "Bearer "},
    ],
)
async def test_a_missing_or_wrong_bearer_is_refused(
    owner_session: OwnerSessionFactory, app_session: AppSessionFactory, headers: dict[str, str]
) -> None:
    tenant = await _tenant(owner_session)
    asked = _register(_DEFAULTS)
    async with _http() as http:
        r = await http.post(f"/admin/tenants/{tenant}/default-auto", headers=headers)
    assert r.status_code == 401, r.text
    assert r.headers["www-authenticate"] == "Bearer"
    assert asked == []
    assert await _auto(app_session, tenant) is None


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer "}])
async def test_without_a_configured_token_the_route_is_unreachable(
    owner_session: OwnerSessionFactory, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    tenant = await _tenant(owner_session)
    monkeypatch.setattr(get_settings(), "tenant_provisioning_token", "", raising=False)
    _register(_DEFAULTS)
    async with _http() as http:
        r = await http.post(f"/admin/tenants/{tenant}/default-auto", headers=headers)
    assert r.status_code == 401, r.text


async def test_an_operator_token_is_not_the_service_bearer(
    owner_session: OwnerSessionFactory,
) -> None:
    from oc8.auth import get_identity_provider

    tenant = await _tenant(owner_session)
    _register(_DEFAULTS)
    operator = get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")
    async with _http() as http:
        r = await http.post(
            f"/admin/tenants/{tenant}/default-auto",
            headers={"Authorization": f"Bearer {operator}"},
        )
    assert r.status_code == 401, r.text


async def _refresh_events(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.AuditEvent)
            .where(m.AuditEvent.tenant_id == tenant, m.AuditEvent.action == "default_auto_refresh")
            .order_by(m.AuditEvent.seq)
        )
        return list(rows.scalars().all())


async def test_a_refresh_that_wrote_something_is_audited(
    owner_session: OwnerSessionFactory, app_session: AppSessionFactory
) -> None:
    tenant = await _tenant(owner_session)
    url = f"/admin/tenants/{tenant}/default-auto"
    async with _http() as http:
        # Nothing written, nothing to audit.
        assert (await http.post(url, headers=_AUTH)).json()["result"] == "skipped"
        assert await _refresh_events(app_session, tenant) == []

        _register(_DEFAULTS)
        assert (await http.post(url, headers=_AUTH)).json()["result"] == "created"
        assert (await http.post(url, headers=_AUTH)).json()["result"] == "unchanged"
        _register(_CHANGED)
        assert (await http.post(url, headers=_AUTH)).json()["result"] == "updated"

    auto = await _auto(app_session, tenant)
    assert auto is not None
    events = await _refresh_events(app_session, tenant)
    assert [e.resource["result"] for e in events] == ["created", "updated"]
    for event in events:
        assert (event.actor_type, event.actor_id, event.category) == (
            "system",
            None,
            "model_router",
        )
        assert event.resource["model_config_id"] == str(auto.id)
    assert events[-1].resource["tiers"] == auto.params["tiers"]


async def test_a_skip_names_its_reason(
    owner_session: OwnerSessionFactory, app_session: AppSessionFactory
) -> None:
    tenant = await _tenant(owner_session)
    _register(None)
    async with _http() as http:
        r = await http.post(f"/admin/tenants/{tenant}/default-auto", headers=_AUTH)
    assert (r.status_code, r.json()) == (200, {"result": "skipped", "reason": "provider_none"})
