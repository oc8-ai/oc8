"""Tests for agent narrowing override tracking.

`enforce_narrowing_logins` (agents_write.py) is the ONLY writer of
`Agent.narrowing_overridden_keys` — the column the new "N of M agents deviate"
feature will read. A tool key is only "overridden" if an operator's save
actually changed its value from what was stored before, not merely because
it appears in the payload.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

# tests/api/<this file> -> tests -> backend -> repo root, where capas/ lives.
_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture(autouse=True)
def _plugins_path(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_PLUGINS_DIR))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _token(tenant: uuid.UUID) -> str:
    return get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")


async def test_resaving_an_unchanged_tool_does_not_mark_it_as_overridden(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant,
            name=f"D-{uuid.uuid4().hex}",
            frame={"tools": {"github": {"enabled": True, "read": True, "modify": False}}},
        )
        db.add(department)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=department.id,
            name="Probe",
            narrowing={"tools": {"github": {"enabled": True, "read": True, "modify": False}}},
        )
        db.add(agent)
        await db.flush()
        agent_id = agent.id

    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token(tenant)}"}
            # Resave the narrowing with the exact same value as what's already stored.
            r = await client.put(
                f"/api/v1/agents/{agent_id}/narrowing",
                json={"narrowing": {"tools": {"github": {"enabled": True}}}},
                headers=headers,
            )
            assert r.status_code == 200, r.text

    async with app_session(tenant) as db:
        refreshed = await db.get(m.Agent, agent_id)
        assert refreshed.narrowing_overridden_keys == [], (
            "resending a value identical to what was already stored must not mark it as a "
            "deliberate override"
        )


async def test_resaving_a_tool_with_a_changed_value_does_mark_it_as_overridden(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant,
            name=f"D-{uuid.uuid4().hex}",
            frame={"tools": {"github": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Probe")
        db.add(agent)
        await db.flush()
        agent_id = agent.id

    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token(tenant)}"}
            # The assignment is the narrowing now: switching the tool off
            # is the agent's own choice.
            r = await client.put(
                f"/api/v1/agents/{agent_id}/narrowing",
                json={"narrowing": {"tools": {"github": {"enabled": False}}}},
                headers=headers,
            )
            assert r.status_code == 200, r.text

    async with app_session(tenant) as db:
        refreshed = await db.get(m.Agent, agent_id)
        assert refreshed.narrowing_overridden_keys == ["github"]


async def test_a_realistic_frontend_shaped_resave_with_unchanged_values_is_not_marked_overridden(
    app_session: AppSessionFactory,
) -> None:
    """Regression: the department frame stores `only: None` (never set) and
    has no `connection_id` key at all (only `default_connection_id`, a
    different field with a different meaning); the frontend's `GuardrailValue`
    always sends `only: []` and a `connection_id` key (`null` when unset).
    A raw dict compare between the two never matches on shape alone, so
    EVERY save marked EVERY submitted key overridden regardless of whether
    its actual rights/approval/only VALUE differed from the frame -- this
    silently broke the "N of M agents deviate" aggregate and the agent
    Guardrails tab's own status badge for every real save from the current
    UI, which always resends every currently-relevant key this shape."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant,
            name=f"D-{uuid.uuid4().hex}",
            frame={
                "tools": {
                    "github": {
                        "enabled": True,
                        "read": True,
                        "modify": True,
                        "approval_eur": None,
                        "approval_actions": [],
                        "only": None,
                        "default_connection_id": None,
                    }
                }
            },
        )
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Probe")
        db.add(agent)
        await db.flush()
        agent_id = agent.id

    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token(tenant)}"}
            r = await client.put(
                f"/api/v1/agents/{agent_id}/narrowing",
                json={
                    "narrowing": {
                        "tools": {
                            "github": {
                                "enabled": True,
                                "read": True,
                                "modify": True,
                                "approval_eur": None,
                                "approval_actions": [],
                                "only": [],
                                "connection_id": None,
                            }
                        }
                    }
                },
                headers=headers,
            )
            assert r.status_code == 200, r.text

    async with app_session(tenant) as db:
        refreshed = await db.get(m.Agent, agent_id)
        assert refreshed.narrowing_overridden_keys == [], (
            "the submitted rights/approval/only values are identical to the frame's own -- "
            "only the unrelated connection_id/default_connection_id key names and the "
            "only=[]-vs-None shape differ -- so this must not count as a deliberate override"
        )


async def test_an_empty_only_list_for_a_connection_with_no_value_spec_is_accepted(
    app_session: AppSessionFactory,
) -> None:
    """The frontend's GuardrailValue always sends `only: []` for a tool that
    never had an allowlist -- never `null` -- so this must NOT trip the same
    gate a genuinely non-empty `only` does. Regression for a live-verification
    finding: every real save from the new ToolGuardrailTable UI was 422ing on
    any connection with no value_spec, because `only` was checked with
    `is not None` instead of a real non-empty check."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant,
            name=f"D-{uuid.uuid4().hex}",
            frame={"tools": {"github": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Probe")
        conn = m.McpConnection(
            tenant_id=tenant,
            name="github",
            server_url="",
            transport="stdio",
            config={"_plugin_name": "github_mcp", "_connection_key": "primary"},
        )
        db.add_all([agent, conn])
        await db.flush()
        agent_id = agent.id

    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token(tenant)}"}
            r = await client.put(
                f"/api/v1/agents/{agent_id}/narrowing",
                json={
                    "narrowing": {
                        "tools": {
                            "github": {
                                "enabled": True,
                                "read": True,
                                "modify": True,
                                "only": [],
                            }
                        }
                    }
                },
                headers=headers,
            )
            assert r.status_code == 200, r.text


async def _stored_microsoft365(app_session: AppSessionFactory, agent_id: uuid.UUID) -> dict:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        stored = agent.narrowing["tools"]["microsoft365"]
        assert isinstance(stored, dict)
        return stored


async def _hire_under_a_frame_threshold(
    app_session: AppSessionFactory, sent_eur: float | None
) -> tuple[int, str]:
    """Hiring into a department with a €200 threshold on microsoft365 (no
    value_spec), granting it with `sent_eur` -- the hire wizard no longer sends
    the department's threshold for such a connection."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    policy: dict[str, object] = {"enabled": True, "read": True, "modify": True}
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant,
            name=f"D-{uuid.uuid4().hex}",
            frame={"tools": {"microsoft365": {**policy, "approval_eur": 200}}},
        )
        db.add(department)
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="microsoft365",
                server_url="",
                transport="stdio",
                config={"_plugin_name": "microsoft365", "_connection_key": "primary"},
            )
        )
        await db.flush()
        department_id = department.id

    sent = dict(policy)
    if sent_eur is not None:
        sent["approval_eur"] = sent_eur
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post(
                "/api/v1/agents",
                json={
                    "departmentId": str(department_id),
                    "name": f"A-{uuid.uuid4().hex[:8]}",
                    "roleTitle": "Tester",
                    "mission": "m",
                    "narrowing": {"tools": {"microsoft365": sent}},
                },
                headers={"Authorization": f"Bearer {_token(tenant)}"},
            )
            return r.status_code, r.text


async def test_hiring_without_the_department_threshold_on_a_connection_without_value_spec(
    app_session: AppSessionFactory,
) -> None:
    status_code, text = await _hire_under_a_frame_threshold(app_session, None)
    assert status_code == 201, text


async def test_hiring_with_a_looser_threshold_than_the_department_is_rejected(
    app_session: AppSessionFactory,
) -> None:
    status_code, text = await _hire_under_a_frame_threshold(app_session, 500)
    assert status_code == 422, text
    assert "narrowing_exceeds_frame" in text


async def test_hiring_with_a_zero_threshold_keeps_it(app_session: AppSessionFactory) -> None:
    """In the agent's rules now: every call of the connection asks."""
    import json

    status_code, text = await _hire_under_a_frame_threshold(app_session, 0)
    assert status_code == 201, text
    agent_id = uuid.UUID(json.loads(text)["id"])
    stored = await _stored_microsoft365(app_session, agent_id)
    assert "approval_eur" not in stored
    async with app_session(uuid.UUID(str(ACME_TENANT_ID))) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert {(r["scope"].get("connection"), r["state"]) for r in agent.guardrails["rules"]} == {
            ("microsoft365", "approval")
        }


async def test_hiring_with_a_new_tighter_threshold_nothing_can_enforce_is_refused(
    app_session: AppSessionFactory,
) -> None:
    status_code, text = await _hire_under_a_frame_threshold(app_session, 50)
    assert status_code == 422, text
    assert "value_spec_not_supported" in text


async def _odoo_connection(app_session: AppSessionFactory) -> str:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        conn = m.McpConnection(tenant_id=tenant, name="Odoo", server_url="", transport="stdio")
        db.add(conn)
        await db.flush()
        return str(conn.id)


async def _pin_login(
    app_session: AppSessionFactory, *, frame_login: str | None, own_login: str
) -> list[str]:
    """An agent saves Odoo exactly as its department grants it, except for
    the login it pins; returns the keys recorded as overridden."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    frame_policy: dict[str, object] = {"enabled": True, "read": True, "modify": True}
    if frame_login is not None:
        frame_policy["default_connection_id"] = frame_login
    async with app_session(tenant) as db:
        department = m.Department(
            tenant_id=tenant, name=f"D-{uuid.uuid4().hex}", frame={"tools": {"Odoo": frame_policy}}
        )
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Probe")
        db.add(agent)
        await db.flush()
        agent_id = agent.id
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.put(
                f"/api/v1/agents/{agent_id}/narrowing",
                json={
                    "narrowing": {
                        "tools": {
                            "Odoo": {
                                "enabled": True,
                                "read": True,
                                "modify": True,
                                "connection_id": own_login,
                            }
                        }
                    }
                },
                headers={"Authorization": f"Bearer {_token(tenant)}"},
            )
            assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        return list(agent.narrowing_overridden_keys or [])


async def test_pinning_another_login_than_the_department_is_an_override(
    app_session: AppSessionFactory,
) -> None:
    """Security review of N6: a login is the agent's own choice. Not marked
    overridden, a department change would rewrite the key and swap the
    account the agent acts through."""
    login = await _odoo_connection(app_session)
    assert await _pin_login(app_session, frame_login=None, own_login=login) == ["Odoo"]
    other = await _odoo_connection(app_session)
    assert await _pin_login(app_session, frame_login=other, own_login=login) == ["Odoo"]


async def test_the_department_default_login_is_no_override(
    app_session: AppSessionFactory,
) -> None:
    login = await _odoo_connection(app_session)
    assert await _pin_login(app_session, frame_login=login, own_login=login) == []
