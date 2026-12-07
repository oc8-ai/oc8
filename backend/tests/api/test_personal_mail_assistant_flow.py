"""The shipped `personal_mail_assistant` template, hired for real: both capas
are installed off disk as production does, and a member hires the assistant
into their personal department with their own IMAP/SMTP login. The agent's
mail tools are fixed to that login and it gets exactly one "on new email"
trigger, listening on the same mailbox -- none for Gmail or Microsoft 365,
which the member did not choose."""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.capas.manifest import parse_manifest
from oc8.config import get_settings
from oc8.connections.integrations import integration_from_manifest
from oc8.credentials.service import create_credential
from oc8.departments.personal import ENABLED_KEY, FRAME_KEY
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

# tests/api/<this> -> tests -> backend -> repo root, where capas/ lives.
_CAPAS_DIR = Path(__file__).resolve().parents[3] / "capas"
_MEMBER = "ada"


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


def _headers(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _install(c: AsyncClient, admin: dict[str, str], plugin_id: str, perms: list[str]) -> str:
    r = await c.post("/api/v1/capas/install-from-disk", json={"pluginId": plugin_id}, headers=admin)
    assert r.status_code == 201, r.text
    capa_id = str(r.json()["pluginId"])
    r = await c.post(
        f"/api/v1/capas/{capa_id}/enable", json={"grantedPermissions": perms}, headers=admin
    )
    assert r.status_code == 200, r.text
    return capa_id


async def _mail_tool_key(app_session: AppSessionFactory, tenant: uuid.UUID) -> str:
    async with app_session(tenant) as db:
        version = await db.scalar(
            select(m.CapaVersion)
            .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
            .where(m.Capa.name == "email")
        )
        assert version is not None
        integration = integration_from_manifest(parse_manifest(version.manifest))
        assert integration is not None
        return integration.tool_key


async def _world(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        member = m.OrgMember(
            tenant_id=tenant,
            subject=_MEMBER,
            subject_uuid=subject_uuid_for(_MEMBER),
            display_name="Ada",
        )
        db.add(member)
        await db.flush()
        return tenant, member.id


async def _own_mailbox(app_session: AppSessionFactory, tenant: uuid.UUID, owner: uuid.UUID) -> str:
    async with app_session(tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=tenant,
            name="My GMX test mailbox",
            credential_type="mail_account",
            field_values={
                "incoming_protocol": "imap",
                "incoming_host": "imap.gmx.net",
                "incoming_port": "993",
                "incoming_security": "ssl",
                "smtp_host": "mail.gmx.net",
                "smtp_port": "465",
                "smtp_security": "ssl",
                "username": "ada@example.org",
                "password": "app-password",
                "from_address": "ada@example.org",
            },
            owner_member_id=owner,
        )
        return str(cred.id)


async def test_a_member_hires_the_mail_assistant_on_their_own_mailbox(
    app_session: AppSessionFactory,
) -> None:
    tenant, member_id = await _world(app_session)
    admin = _headers(tenant, "op", "org_admin")
    member = _headers(tenant, _MEMBER, "member")

    async with _http() as c:
        await _install(c, admin, "email", ["mcp:connect", "secrets:use"])
        template_id = await _install(c, admin, "personal_mail_assistant", [])
        # Installed with the template (`plugin_depends`); enabled like any capa.
        r = await c.get("/api/v1/capas", headers=admin)
        assert r.status_code == 200, r.text
        listed_capas = r.json()["items"] if isinstance(r.json(), dict) else r.json()
        (skills_capa,) = [x for x in listed_capas if x["name"] == "mail_skills"]
        r = await c.post(
            f"/api/v1/capas/{skills_capa['id']}/enable",
            json={"grantedPermissions": []},
            headers=admin,
        )
        assert r.status_code == 200, r.text
        tool_key = await _mail_tool_key(app_session, tenant)
        async with app_session(tenant) as db:
            org = await db.get(m.Organization, tenant)
            assert org is not None
            org.settings = {
                ENABLED_KEY: True,
                FRAME_KEY: {tool_key: {"enabled": True, "read": True, "modify": True}},
            }
        credential_id = await _own_mailbox(app_session, tenant, member_id)

        listed = await c.get("/api/v1/personal-department/templates", headers=member)
        assert listed.status_code == 200, listed.text
        (offer,) = [t for t in listed.json() if t["capaId"] == template_id]
        # What the template fills the hire wizard with.
        assert offer["agent"]["name"] == "Mail assistant"
        assert offer["agent"]["roleTitle"] == "Personal mail assistant"
        assert "mailbox" in offer["agent"]["mission"]
        assert {(t["kind"], t["source"]) for t in offer["agent"]["triggers"]} == {
            ("cron", None),
            ("event", "email"),
            ("event", "google_workspace"),
            ("event", "microsoft365"),
        }

        r = await c.post(
            "/api/v1/personal-department/agents",
            json={
                "capaId": template_id,
                "hireToken": offer["hireToken"],
                "connection": {"integration": "email", "credentialId": credential_id},
                "confirmShare": True,
                # Changed in the wizard on top of the template.
                "name": "Ada's inbox",
                "roleTitle": "Inbox helper",
                "mission": "Answer only mails from customers.",
                "avatarColor": "oklch(0.7 0.1 200)",
            },
            headers=member,
        )
        assert r.status_code == 201, r.text
        agent_id = uuid.UUID(r.json()["agentId"])

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.name == "Ada's inbox"
        assert agent.role_title == "Inbox helper"
        assert agent.mission == "Answer only mails from customers."
        assert agent.presentation["avatar_color"] == "oklch(0.7 0.1 200)"
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None and dept.kind == "personal" and dept.owner_member_id == member_id

        (access,) = (
            await db.execute(
                select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent_id)
            )
        ).scalars()
        assert access.tool_key == tool_key
        assert access.mode == "fixed"
        assert str(access.credential_id) == credential_id

        triggers: list[Any] = list(
            (await db.execute(select(m.Trigger).where(m.Trigger.agent_id == agent_id))).scalars()
        )
        # The three scheduled runs (summary, follow-up, deadline check) and
        # the mail trigger of the capa the member chose.
        crons = sorted(t.cron_expression for t in triggers if t.kind == "cron")
        assert crons == ["0 6 * * 1-5", "0 8,14 * * 1-5", "30 6 * * 1-5"]
        assert all(t.created_by_member_id == member_id for t in triggers)
        events = [t for t in triggers if t.kind == "event"]
        assert [(t.event_source, t.event_type) for t in events] == [("email", "mail.received")]
        (trigger,) = events
        assert str(trigger.event_target_credential_id) == credential_id
        # The template names the folder; the filters added in email 1.2.0 stay empty.
        assert trigger.event_config == {
            "folder": "INBOX",
            "from_contains": "",
            "subject_contains": "",
        }
        assert trigger.enabled is True
        assert trigger.created_by_member_id == member_id

        assigned = set(
            (
                await db.execute(
                    select(m.Skill.name)
                    .join(m.SkillVersion, m.SkillVersion.skill_id == m.Skill.id)
                    .join(
                        m.SkillAssignment, m.SkillAssignment.skill_version_id == m.SkillVersion.id
                    )
                    .where(m.SkillAssignment.agent_id == agent_id)
                )
            ).scalars()
        )
        assert assigned == {
            "Sort a mail",
            "Answer a request",
            "Put a decision to the owner",
            "Spot phishing",
            "Arrange a meeting",
            "Follow up",
            "Daily summary",
            "Write in my style",
            "File a mail",
            "Track deadlines",
        }

        # Safe by default: what leaves the mailbox waits for the owner,
        # drafting and filing do not, deleting is out of reach.
        hired = await db.get(m.Agent, agent_id)
        assert hired is not None
        policy = hired.narrowing["tools"]["email"]
        assert {"mail_send", "mail_reply", "mail_forward"} <= set(policy["approval_actions"])
        assert "mail_delete" not in policy["only"]
        assert "mail_draft" not in policy["approval_actions"]
