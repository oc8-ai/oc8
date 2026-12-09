"""Every hire stores rules: a template hire (`instantiate_agent`, which the
personal-template hire goes through too) and a department template
(`instantiate_department`) start from their department's frame and the
template's narrowing, converted exactly as `POST /agents` converts them
(`guardrails.save.starting_rules`). Without that, the agent stored `{}` and
the runtime read the live shared frame (`legacy.guardrails_of`) instead,
so a later frame edit changed it without a publish, and the first save in
"Was darf er?" dropped the department's limits. The tenant Assistant is the
one agent without rules (as migrations 0162/0163 leave it)."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from oc8 import models as m
from oc8.capas.service import install_plugin, instantiate_agent, instantiate_department
from tests.conftest import AppSessionFactory

#: A shared frame from before the rules: mail may read, not change.
FRAME = {"tools": {"mail": {"enabled": True, "read": True, "modify": False}}}


def _never_changes_on(gs: dict[str, object], connection: str) -> bool:
    rules = gs.get("rules")
    assert isinstance(rules, list)
    return any(
        r["scope"].get("connection") == connection
        and r["scope"].get("kind") == "change"
        and r["state"] == "never"
        for r in rules
    )


async def test_a_template_hire_stores_its_departments_rules(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    manifest: dict[str, object] = {
        "name": "mail_helper",
        "version": "1.0.0",
        "type": "agent_template",
        "trust": "first_party",
        "summary": "Mail.",
        "agent_template": {"name": "Mia", "mission": "Answer mail."},
    }
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame=FRAME)
        db.add(dept)
        await db.flush()
        version = await install_plugin(db, tenant_id=tenant, manifest_data=manifest)
        agent = await instantiate_agent(
            db, tenant_id=tenant, version=version, department_id=dept.id
        )
        assert agent.guardrails["basic"]
        assert _never_changes_on(agent.guardrails, "mail")
        # The published v1 carries them, and each rule has a status row.
        v1 = await db.get(m.AgentVersion, agent.current_version_id)
        assert v1 is not None and v1.payload["guardrails"] == agent.guardrails
        statuses = (
            (
                await db.execute(
                    select(m.AgentGuardrailRuleStatus).where(
                        m.AgentGuardrailRuleStatus.agent_id == agent.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {s.rule_id for s in statuses} == {r["id"] for r in agent.guardrails["rules"]}


async def test_a_department_template_stores_rules_for_every_agent(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    version = m.CapaVersion(
        tenant_id=tenant,
        capa_id=uuid.uuid4(),
        semver="1.0.0",
        manifest={
            "name": "support",
            "version": "1.0.0",
            "type": "department_template",
            "department_template": {
                "frame": FRAME,
                "agents": [
                    {"name": "Lead", "mission": "lead", "is_team_lead": True},
                    {
                        "name": "Rep",
                        "mission": "answer",
                        "reports_to": "Lead",
                        # The template narrows further: no reading either.
                        "narrowing": {
                            "tools": {"mail": {"enabled": True, "read": False, "modify": False}}
                        },
                    },
                ],
            },
        },
        artifact_hash=b"x",
        permissions=[],
        capabilities=[],
        entry_points={},
    )
    async with app_session(tenant) as db:
        dept = await instantiate_department(db, tenant_id=tenant, version=version, name="Support")
        agents = {
            a.name: a
            for a in (
                await db.execute(select(m.Agent).where(m.Agent.department_id == dept.id))
            ).scalars()
        }
        for agent in agents.values():
            assert agent.guardrails.get("rules"), agent.name
            assert _never_changes_on(agent.guardrails, "mail"), agent.name
        # The template's own narrowing became rules too.
        rep = agents["Rep"]
        assert any(
            r["scope"].get("connection") == "mail"
            and r["scope"].get("kind") == "read"
            and r["state"] == "never"
            for r in rep.guardrails["rules"]
        )


async def test_a_template_departments_write_and_send_become_modify(
    app_session: AppSessionFactory,
) -> None:
    """The shipped templates (`crm_vertrieb_agent`, `helpdesk_support_agent`)
    write `write = true, send = true`, meaning "may change". The frame is
    stored with the typed key, so the write side accepts it and the agents'
    rules do not forbid changes."""
    tenant = uuid.uuid4()
    version = m.CapaVersion(
        tenant_id=tenant,
        capa_id=uuid.uuid4(),
        semver="1.0.0",
        manifest={
            "name": "crm",
            "version": "1.0.0",
            "type": "department_template",
            "department_template": {
                "frame": {
                    "tools": {
                        "odoo": {"enabled": True, "read": True, "write": True, "send": True},
                        "mail": {"enabled": True, "read": True, "write": False},
                    }
                },
                "agents": [{"name": "Rep", "mission": "sell", "is_team_lead": True}],
            },
        },
        artifact_hash=b"x",
        permissions=[],
        capabilities=[],
        entry_points={},
    )
    async with app_session(tenant) as db:
        dept = await instantiate_department(db, tenant_id=tenant, version=version, name="CRM")
        tools = dept.frame["tools"]
        assert tools["odoo"] == {"enabled": True, "read": True, "modify": True}
        assert tools["mail"] == {"enabled": True, "read": True, "modify": False}
        (rep,) = (
            await db.execute(select(m.Agent).where(m.Agent.department_id == dept.id))
        ).scalars()
        assert not _never_changes_on(rep.guardrails, "odoo")
        assert _never_changes_on(rep.guardrails, "mail")
