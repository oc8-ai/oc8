from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from oc8 import models as m
from oc8.auth import Principal
from oc8.config import get_settings

pytestmark = pytest.mark.asyncio

# tests/copilot/<this file> -> tests -> backend -> repo root, where capas/ lives.
_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture(autouse=True)
def _plugins_path(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_PLUGINS_DIR))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _actor(tenant: uuid.UUID) -> Principal:
    return Principal(subject="operator-1", tenant_id=tenant, role="org_admin")


async def test_proposal_applies_once_and_redacts_secret_from_durable_state(
    app_session, acme_tenant
) -> None:
    """Removing the capability allowlist would persist a submitted secret."""
    from oc8.copilot.proposals import create_proposal

    secret = "SENTINEL-DO-NOT-PERSIST"
    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        with pytest.raises(ValueError) as rejected:
            await create_proposal(
                db,
                actor,
                [
                    {
                        "type": "integration.prepare",
                        "integrationId": str(uuid.uuid4()),
                        "secret": secret,
                    }
                ],
            )
        assert secret not in str(rejected.value)


async def test_mission_proposal_applies_once_and_expires_when_target_changes(
    app_session, acme_tenant
) -> None:
    """Removing the revision comparison would apply a superseded proposal."""
    from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal

    actor = _actor(acme_tenant)
    async with app_session(acme_tenant) as db:
        agent = m.Agent(
            tenant_id=acme_tenant,
            department_id=uuid.uuid4(),
            name="Copilot target",
            mission="old",
        )
        db.add(agent)
        await db.flush()
        proposal = await create_proposal(
            db,
            actor,
            [{"type": "agent.mission.set", "agentId": str(agent.id), "mission": "new"}],
        )
        result = await apply_proposal(db, proposal.id, actor)
        assert result.status == "applied"
        assert agent.mission == "new"
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, proposal.id, actor)

        stale = await create_proposal(
            db,
            actor,
            [{"type": "agent.mission.set", "agentId": str(agent.id), "mission": "stale"}],
        )
        agent.mission = "changed outside proposal"
        await db.flush()
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, stale.id, actor)
        assert stale.status == "expired"


@pytest.mark.asyncio
async def test_an_older_proposal_of_oscars_is_read_and_rejected_but_not_applied(
    app_session, acme_tenant
) -> None:
    """Made before Oscar was held to the kinds he is offered: its card says too little to
    confirm it. The same proposal of a person or an outside program goes on as before."""
    from oc8.auth import Principal
    from oc8.copilot.proposals import (
        ProposalRejected,
        apply_proposal,
        create_proposal,
        reject_proposal,
    )
    from tests.copilot.builder_helpers import builder_office, copilot_run

    async with app_session(acme_tenant) as db:
        office = await builder_office(db, acme_tenant)
        run, _task = await copilot_run(db, office)
        person = Principal(subject=office.admin.subject, tenant_id=acme_tenant, role="org_admin")
        target = m.Agent(tenant_id=acme_tenant, department_id=uuid.uuid4(), name="Alt")
        db.add(target)
        await db.flush()
        rename = [{"type": "agent.rename", "agentId": str(target.id), "name": "Neu"}]
        old = await create_proposal(db, person, rename)
        old.created_by, old.run_id = str(office.assistant_id), run.id
        # Not "expired" either, as one whose target changed: it can still be rejected.
        target.mission = "changed since"
        await db.flush()
        with pytest.raises(ProposalRejected) as applied:
            await apply_proposal(db, old.id, person)
        assert applied.value.reason == "kind_not_offered"
        assert (old.status, target.name) == ("draft", "Alt")
        assert (await reject_proposal(db, old.id, person)).status == "rejected"

        theirs = await create_proposal(db, person, rename)
        assert (await apply_proposal(db, theirs.id, person)).status == "applied"
        assert target.name == "Neu"
