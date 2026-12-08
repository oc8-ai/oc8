"""Migration 0162 turns every agent's old guardrail settings into rules, on
the agent row and on every version a run may be pinned to; a rollback to a
version from before it converts the same way. The upgrade runs inside a
transaction that is rolled back."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from oc8 import models as m
from oc8.agents.versioning import apply_payload, draft_status, payload_hash, snapshot_agent
from oc8.constants import ACME_TENANT_ID
from oc8.guardrails.legacy import assignment_only, guardrails_json, rules_from_legacy
from oc8.guardrails.model import parse_guardrails, rule_hash
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "0162_guardrail_rules_backfill.py"
)

FRAME = {
    "tools": {
        "mail": {"enabled": True, "read": True, "modify": True, "approval_eur": 500},
        "odoo": {"enabled": False, "read": True, "modify": True},
    }
}
NARROWING = {
    "tools": {
        "mail": {
            "enabled": True,
            "read": True,
            "modify": True,
            "connection_id": "c-1",
            "approval_actions": ["mail_send"],
            "conditions": [
                {
                    "attribute": "recipients",
                    "datatype": "number",
                    "operator": ">",
                    "value": 10,
                    "then": "deny",
                }
            ],
        },
        "odoo": {"enabled": True, "read": True, "modify": True},
    },
    "memory": {"department": ["read"]},
}
DEFINITION = {"autonomy": "conservative", "max_steps": 7}


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0162", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade(sync_conn: sa.Connection) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        _module().upgrade()


def _downgrade(sync_conn: sa.Connection) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        _module().downgrade()


@pytest.fixture
async def conn(pg_url: str) -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(pg_url)
    try:
        async with engine.connect() as connection:
            await connection.begin()
            try:
                yield connection
            finally:
                await connection.rollback()
    finally:
        await engine.dispose()


def _legacy_payload(agent: m.Agent) -> dict[str, Any]:
    """A version payload from before rules: no `guardrails` key."""
    return {
        "mission": agent.mission,
        "role_title": agent.role_title,
        "definition": dict(agent.definition),
        "model_config_id": None,
        "narrowing": dict(agent.narrowing),
        "narrowing_overridden_keys": [],
        "role_id": None,
        "runtime_ref": agent.runtime_ref,
        "is_team_lead": False,
        "skill_assignments": [],
        "knowledge_grants": [],
    }


async def _seed(
    db: AsyncSession, tenant: uuid.UUID, *, assistant: bool = False, deleted: bool = False
) -> tuple[m.Agent, m.AgentVersion]:
    department = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex}", frame=FRAME)
    db.add(department)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=department.id,
        name=f"A-{uuid.uuid4().hex[:8]}",
        mission="m",
        definition=DEFINITION,
        narrowing=NARROWING,
        presentation={"approval_value_eur": 800},
        is_tenant_assistant=assistant,
    )
    if deleted:
        agent.deleted_at = sa.func.now()
    db.add(agent)
    await db.flush()
    payload = _legacy_payload(agent)
    version = m.AgentVersion(
        tenant_id=tenant,
        agent_id=agent.id,
        version_no=1,
        payload={**payload, "_meta": {"rolled_back_from": 3}},
        payload_hash=payload_hash(payload),
    )
    db.add(version)
    await db.flush()
    agent.current_version_id = version.id
    await db.flush()
    return agent, version


async def test_backfill_converts_agent_and_versions(conn: AsyncConnection) -> None:
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, version = await _seed(db, tenant)
    assert (await draft_status(db, agent)).dirty is True  # no `guardrails` in v1

    await conn.run_sync(_upgrade)
    await conn.run_sync(_upgrade)  # idempotent
    await db.refresh(agent)
    await db.refresh(version)

    expected = rules_from_legacy(
        frame=FRAME,
        narrowing=NARROWING,
        definition=DEFINITION,
        agent_threshold_eur=800,
        admin_frame=False,
    )
    assert expected.rules  # the frame threshold, the condition, the tool approval
    assert agent.guardrails == guardrails_json(expected)
    assert version.payload["guardrails"] == agent.guardrails
    assert agent.narrowing == {
        "tools": {"mail": {"enabled": True, "read": True, "modify": True, "connection_id": "c-1"}},
        "memory": {"department": ["read"]},
    }
    assert version.payload["narrowing"] == agent.narrowing
    assert agent.definition == DEFINITION  # autonomy stays, dormant
    assert version.payload["_meta"] == {"rolled_back_from": 3}
    stored = {k: v for k, v in version.payload.items() if k != "_meta"}
    assert version.payload_hash == payload_hash(stored)
    assert (await draft_status(db, agent)).dirty is False

    statuses = (
        await conn.execute(
            sa.text(
                'SELECT rule_id, rule_hash, "check", tenant_id FROM agent_guardrail_rule_status '
                "WHERE agent_id = :a"
            ),
            {"a": agent.id},
        )
    ).all()
    gs = parse_guardrails(agent.guardrails, strict=True)
    assert sorted((s.rule_id, s.rule_hash) for s in statuses) == sorted(
        (r.id, rule_hash(r)) for r in gs.rules
    )
    assert {s.check for s in statuses} == {"checkable"}
    assert {s.tenant_id for s in statuses} == {tenant}


async def test_assistant_and_deleted_agents_are_skipped(conn: AsyncConnection) -> None:
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    assistant, assistant_v1 = await _seed(db, tenant, assistant=True)
    deleted, deleted_v1 = await _seed(db, tenant, deleted=True)

    await conn.run_sync(_upgrade)
    for row in (assistant, assistant_v1, deleted, deleted_v1):
        await db.refresh(row)
    assert assistant.guardrails == {} and assistant.narrowing == NARROWING
    assert deleted.guardrails == {} and deleted.narrowing == NARROWING
    assert "guardrails" not in assistant_v1.payload
    assert "guardrails" not in deleted_v1.payload


async def test_a_version_of_its_own_converts_from_its_own_narrowing(
    conn: AsyncConnection,
) -> None:
    """A pinned older version keeps its own (stricter) settings."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    _agent, v1 = await _seed(db, tenant)
    older_narrowing = {"tools": {"mail": {"enabled": True, "read": True, "modify": False}}}
    v1.payload = {**v1.payload, "narrowing": older_narrowing}
    await db.flush()

    await conn.run_sync(_upgrade)
    await db.refresh(v1)
    gs = parse_guardrails(v1.payload["guardrails"], strict=True)
    assert any(r.scope.kind == "change" and r.state == "never" for r in gs.rules)
    assert v1.payload["narrowing"] == assignment_only(FRAME, older_narrowing, admin_frame=False)


async def test_downgrade_keeps_the_rules(conn: AsyncConnection) -> None:
    """Nothing to undo: the old columns were never dropped. The guardrail
    fields of the narrowing are not restored."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, _v1 = await _seed(db, tenant)
    await conn.run_sync(_upgrade)
    await conn.run_sync(_downgrade)
    await db.refresh(agent)
    assert agent.guardrails != {}
    assert "approval_actions" not in agent.narrowing["tools"]["mail"]


async def test_rollback_to_pre_migration_version_converts(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex}", frame=FRAME)
        db.add(department)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=department.id,
            name=f"A-{uuid.uuid4().hex[:8]}",
            mission="now",
            presentation={"approval_value_eur": 800},
            guardrails={"basic": "selbststaendig", "rules": []},
        )
        db.add(agent)
        await db.flush()
        old = {
            **(await snapshot_agent(db, agent)),
            "mission": "then",
            "definition": DEFINITION,
            "narrowing": NARROWING,
        }
        del old["guardrails"]

        await apply_payload(db, agent, old)

        expected = rules_from_legacy(
            frame=FRAME,
            narrowing=NARROWING,
            definition=DEFINITION,
            agent_threshold_eur=800,
            admin_frame=False,
        )
        assert agent.mission == "then"
        assert agent.guardrails == guardrails_json(expected)
        assert agent.narrowing == assignment_only(FRAME, NARROWING, admin_frame=False)
        rows = (
            (
                await db.execute(
                    sa.select(m.AgentGuardrailRuleStatus).where(
                        m.AgentGuardrailRuleStatus.agent_id == agent.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert sorted((r.rule_id, r.rule_hash, r.check) for r in rows) == sorted(
            (r.id, rule_hash(r), "checkable") for r in expected.rules
        )

        # Applying it again finds the rows already there.
        await apply_payload(db, agent, old)
        await db.flush()


async def test_rollback_to_a_version_with_rules_keeps_them(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        department = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex}", frame=FRAME)
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="A", mission="m")
        db.add(agent)
        await db.flush()
        payload = {**(await snapshot_agent(db, agent)), "narrowing": NARROWING, "guardrails": {}}
        await apply_payload(db, agent, payload)
        assert agent.guardrails == {}
        assert agent.narrowing == NARROWING
