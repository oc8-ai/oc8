"""The hire wizard's department templates: `GET /capas/agent-templates` lists
the enabled department agent templates with what each fills the wizard with,
and `POST /capas/{id}/instantiate` takes what the person changed on top --
name, role, mission, model, avatar colour -- without granting anything."""

from __future__ import annotations

import base64
import uuid
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import config
from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CAPAS_DIR = Path(__file__).resolve().parents[3] / "capas"
_TEMPLATE = "academic_psychologist"


@pytest.fixture(autouse=True)
def _real_capas_dir_with_kek(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS_DIR))
    get_settings.cache_clear()
    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


def _admin(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _world(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        dept = m.Department(tenant_id=tenant, name="Research", frame={})
        model = m.ModelConfig(tenant_id=tenant, provider="openai", model="gpt-test")
        db.add_all([dept, model])
        await db.flush()
        return tenant, dept.id, model.id


async def test_the_wizard_lists_a_template_and_hires_it_with_the_changes(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id, model_id = await _world(app_session)
    admin = _admin(tenant)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                "/api/v1/capas/install-from-disk", json={"pluginId": _TEMPLATE}, headers=admin
            )
            assert r.status_code == 201, r.text
            capa_id = r.json()["pluginId"]
            r = await c.post(
                f"/api/v1/capas/{capa_id}/enable", json={"grantedPermissions": []}, headers=admin
            )
            assert r.status_code == 200, r.text
            listed = await c.get("/api/v1/capas/agent-templates", headers=admin)
            assert listed.status_code == 200, listed.text
            (tpl,) = [t for t in listed.json() if t["capaId"] == capa_id]
            assert tpl["agent"]["name"] == "Psychologist"
            assert tpl["agent"]["roleTitle"] == "Psychologist"
            assert tpl["agent"]["mission"].startswith("You are Psychologist")
            assert tpl["agent"]["triggers"] == []

            r = await c.post(
                f"/api/v1/capas/{capa_id}/instantiate",
                json={
                    "departmentId": str(dept_id),
                    "name": "Dr. Mia",
                    "roleTitle": "Team coach",
                    "mission": "Coach the team.",
                    "modelConfigId": str(model_id),
                    "avatarColor": "oklch(0.6 0.1 30)",
                },
                headers=admin,
            )
            assert r.status_code == 201, r.text
            agent_id = uuid.UUID(r.json()["agentId"])

            missing = await c.post(
                f"/api/v1/capas/{capa_id}/instantiate",
                json={"departmentId": str(dept_id), "modelConfigId": str(uuid.uuid4())},
                headers=admin,
            )
            assert missing.status_code == 422, missing.text

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.name == "Dr. Mia"
        assert agent.role_title == "Team coach"
        assert agent.mission == "Coach the team."
        assert agent.model_config_id == model_id
        assert agent.presentation["avatar_color"] == "oklch(0.6 0.1 30)"
        # Skills stay the template's.
        assert agent.definition["skills"] == [
            "Psychologist task delivery",
            "Psychologist quality review",
        ]
