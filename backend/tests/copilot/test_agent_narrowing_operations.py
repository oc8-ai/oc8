"""agent.narrowing.set / agent.narrowing.reset -- mirrors PUT /agents/{id}/
narrowing and POST /agents/{id}/narrowing/{key}/reset exactly, through
apply_operation instead of the REST route."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from oc8 import models as m
from oc8.agents.versioning import draft_status, publish_version, version_payload
from oc8.auth import Principal
from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal

pytestmark = pytest.mark.asyncio

_CAPAS_DIR = str(Path(__file__).resolve().parents[3] / "capas")


def _actor(tenant: uuid.UUID) -> Principal:
    return Principal(subject="operator-1", tenant_id=tenant, role="org_admin")


async def test_narrowing_set_rejects_a_system_the_department_switched_off(
    app_session, acme_tenant
) -> None:
    """The same refusal PUT /agents/{id}/narrowing makes: a connection the
    department switched off stays off for every agent of it."""
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(
            tenant_id=acme_tenant,
            name="Sales",
            frame={"tools": {"github_mcp": {"enabled": False}}},
        )
        db.add(dept)
        await db.flush()
        # A name distinct from other copilot tests' "Nora" -- `app_session`
        # commits, and several other files look up an agent by
        # `name == "Nora"` in this same session-scoped `acme_tenant`.
        agent = m.Agent(tenant_id=acme_tenant, department_id=dept.id, name="Petra", definition={})
        db.add(agent)
        await db.flush()

        proposal = await create_proposal(
            db,
            actor,
            [
                {
                    "type": "agent.narrowing.set",
                    "agentId": str(agent.id),
                    "narrowing": {"tools": {"github_mcp": {"enabled": True}}},
                }
            ],
        )
        with pytest.raises(ProposalRejected) as caught:
            await apply_proposal(db, proposal.id, actor)
        assert caught.value.reason == "system_outside_frame"


@pytest.mark.parametrize(
    "entry",
    [
        {"enabled": True, "read": True, "modify": False},
        {"enabled": True, "approval_eur": 200},
        {"enabled": True, "only": ["mail_send"]},
        {"enabled": True, "limits": [{"tools": ["mail_send"], "max": 5, "per": "day"}]},
    ],
)
async def test_narrowing_set_only_assigns(app_session, acme_tenant, entry) -> None:
    """Assignment only, as PUT /agents/{id}/narrowing: what the agent may do
    on a connection is its rules (`agent.guardrails.set`), never its
    narrowing -- refused (`guardrails_moved`), nothing written."""
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(tenant_id=acme_tenant, name="Sales", frame={"tools": {}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=acme_tenant, department_id=dept.id, name="Petra", definition={})
        db.add(agent)
        await db.flush()
        proposal = await create_proposal(
            db,
            actor,
            [
                {
                    "type": "agent.narrowing.set",
                    "agentId": str(agent.id),
                    "narrowing": {"tools": {"microsoft365": entry}},
                }
            ],
        )
        with pytest.raises(ProposalRejected) as caught:
            await apply_proposal(db, proposal.id, actor)
        assert caught.value.reason == "guardrails_moved"
        await db.refresh(agent)
        assert not (agent.narrowing or {}).get("tools")


async def test_narrowing_reset_removes_one_key_and_its_override_marker(
    app_session, acme_tenant
) -> None:
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(tenant_id=acme_tenant, name="Sales", frame={"tools": {}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=acme_tenant,
            department_id=dept.id,
            name="Petra",
            definition={},
            narrowing={"tools": {"github_mcp": {"enabled": False}}},
            narrowing_overridden_keys=["github_mcp"],
        )
        db.add(agent)
        await db.flush()

        proposal = await create_proposal(
            db,
            actor,
            [
                {
                    "type": "agent.narrowing.reset",
                    "agentId": str(agent.id),
                    "connectionName": "github_mcp",
                }
            ],
        )
        result = await apply_proposal(db, proposal.id, actor)
        assert result.status == "applied"

        await db.refresh(agent)
        assert "github_mcp" not in agent.narrowing.get("tools", {})
        assert "github_mcp" not in (agent.narrowing_overridden_keys or [])


async def test_narrowing_reset_rejects_a_key_not_currently_set(app_session, acme_tenant) -> None:
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(tenant_id=acme_tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=acme_tenant, department_id=dept.id, name="Petra", definition={})
        db.add(agent)
        await db.flush()

        proposal = await create_proposal(
            db,
            actor,
            [
                {
                    "type": "agent.narrowing.reset",
                    "agentId": str(agent.id),
                    "connectionName": "github_mcp",
                }
            ],
        )
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, proposal.id, actor)


async def test_narrowing_set_on_a_published_agent_is_published(app_session, acme_tenant) -> None:
    """Runs execute the published version: an approved tool-access change on
    an agent with no draft goes live, override marker included. It used to
    stay a draft because the override marker (a versioned column) was written
    before the draft check."""
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(tenant_id=acme_tenant, name="Sales", frame={"tools": {}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=acme_tenant, department_id=dept.id, name="Petra", definition={})
        db.add(agent)
        await db.flush()
        await publish_version(db, agent, origin="system")
        narrowing = {"tools": {"odoo": {"enabled": True}}}
        proposal = await create_proposal(
            db,
            actor,
            [{"type": "agent.narrowing.set", "agentId": str(agent.id), "narrowing": narrowing}],
        )
        result = await apply_proposal(db, proposal.id, actor)
        assert result.status == "applied"

        await db.refresh(agent)
        assert agent.narrowing_overridden_keys == ["odoo"]
        assert not (await draft_status(db, agent)).dirty
        live = await db.get(m.AgentVersion, agent.current_version_id)
        assert live is not None and live.version_no == 2
        assert version_payload(live)["narrowing"] == {
            "tools": {"odoo": {"enabled": True, "read": True, "modify": True}}
        }


async def test_a_copilot_change_to_a_pending_hire_is_held_as_a_draft(
    app_session, acme_tenant
) -> None:
    """Review of round 7: a Copilot change published over a hire that awaits
    approval. It is held in the working copy; the published v1 -- what the
    approver approves -- stays as it was."""
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        dept = m.Department(tenant_id=acme_tenant, name="Sales", frame={"tools": {}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=acme_tenant,
            department_id=dept.id,
            name="Pia",
            definition={},
            status="pending_approval",
        )
        db.add(agent)
        await db.flush()
        await publish_version(db, agent, at_hire=True, origin="system")
        narrowing = {"tools": {"odoo": {"enabled": True}}}
        proposal = await create_proposal(
            db,
            actor,
            [{"type": "agent.narrowing.set", "agentId": str(agent.id), "narrowing": narrowing}],
        )
        assert (await apply_proposal(db, proposal.id, actor)).status == "applied"
        await db.refresh(agent)
        live = await db.get(m.AgentVersion, agent.current_version_id)
        assert live is not None and live.version_no == 1
        assert (await draft_status(db, agent)).dirty
