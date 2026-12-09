"""The dev seed's agents start from stored rules, as a hire does
(`guardrails.save.starting_rules`), so they run on the stored-rule path
instead of reading the live department frame (`legacy.guardrails_of`)."""

from __future__ import annotations

import base64
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import Settings
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.save import starting_rules

CAPAS = Path(__file__).resolve().parents[3] / "capas"


@pytest.mark.asyncio
async def test_every_seeded_agent_stores_its_starting_rules(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import AGENTS, _seed_acme, det

    settings = Settings(
        demo=False,
        capas_path=str(CAPAS),
        secret_kek=base64.b64encode(bytes(range(32))).decode(),
        _env_file=None,
    )
    for target in ("oc8.seed.get_settings", "oc8.capas.discovery.get_settings"):
        monkeypatch.setattr(target, lambda: settings)
    tid = uuid.uuid4()
    monkeypatch.setattr("oc8.seed.ACME_TENANT_ID", tid)

    async with app_session(tid) as session:
        await _seed_acme(session)
        await session.flush()
        for row in AGENTS:
            agent = await session.get(m.Agent, det(tid, "agent", row[0]))
            assert agent is not None
            dept = await session.get(m.Department, agent.department_id)
            assert dept is not None
            expected = starting_rules(
                dict(dept.frame or {}),
                narrowing_tools=(agent.narrowing or {}).get("tools", {}),
                agent_threshold_eur=None,
                personal=False,
            )
            assert agent.guardrails == guardrails_json(expected), row[0]
            statuses = (
                (
                    await session.execute(
                        select(m.AgentGuardrailRuleStatus.rule_id).where(
                            m.AgentGuardrailRuleStatus.agent_id == agent.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(statuses) == sorted(r.id for r in expected.rules), row[0]
