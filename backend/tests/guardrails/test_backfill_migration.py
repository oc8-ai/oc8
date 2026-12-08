"""Migration 0162 adds rules from every agent's old guardrail settings -- on
the agent row, on every version a run may be pinned to and on every test
suite's frozen payload -- and leaves the old settings where they are. A
rollback to a version from before it converts the same way. The upgrade runs
inside a transaction that is rolled back."""

from __future__ import annotations

import copy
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
from oc8.agent_tests.gate import _draft_suite
from oc8.agent_tests.suites import draft_suite
from oc8.agents.versioning import apply_payload, draft_status, payload_hash, snapshot_agent
from oc8.constants import ACME_TENANT_ID
from oc8.guardrails.legacy import guardrails_json, rules_from_legacy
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


def _expected(narrowing: dict[str, Any] = NARROWING) -> dict[str, Any]:
    return guardrails_json(
        rules_from_legacy(
            frame=FRAME,
            narrowing=narrowing,
            definition=DEFINITION,
            agent_threshold_eur=800,
            admin_frame=False,
        )
    )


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
        "definition": copy.deepcopy(agent.definition),
        "model_config_id": None,
        "narrowing": copy.deepcopy(agent.narrowing),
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
        definition=copy.deepcopy(DEFINITION),
        narrowing=copy.deepcopy(NARROWING),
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


async def _suite(
    db: AsyncSession,
    agent: m.Agent,
    payload: dict[str, Any],
    digest: bytes,
    version: m.AgentVersion | None = None,
) -> m.AgentTestSuiteRun:
    suite = m.AgentTestSuiteRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        agent_version_id=version.id if version is not None else None,
        payload=payload,
        payload_hash=digest,
        state="done",
        passed=1,
    )
    db.add(suite)
    await db.flush()
    return suite


async def _rows(conn: AsyncConnection, sql: str, **params: Any) -> list[Any]:
    return list((await conn.execute(sa.text(sql), params)).all())


async def test_backfill_adds_rules_to_agent_and_versions_and_keeps_the_narrowing(
    conn: AsyncConnection,
) -> None:
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, version = await _seed(db, tenant)
    assert (await draft_status(db, agent)).dirty is True  # no `guardrails` in v1

    await conn.run_sync(_upgrade)
    await conn.run_sync(_upgrade)  # idempotent
    await db.refresh(agent)
    await db.refresh(version)

    assert agent.guardrails == _expected()
    assert parse_guardrails(agent.guardrails, strict=False).rules
    assert version.payload["guardrails"] == agent.guardrails
    # Nothing is taken away yet: the old settings stay, dormant.
    assert agent.narrowing == NARROWING
    assert version.payload["narrowing"] == NARROWING
    assert agent.definition == DEFINITION
    assert version.payload["_meta"]["rolled_back_from"] == 3
    stored = {k: v for k, v in version.payload.items() if k != "_meta"}
    assert version.payload_hash == payload_hash(stored)
    assert (await draft_status(db, agent)).dirty is False

    statuses = await _rows(
        conn,
        'SELECT rule_id, rule_hash, "check", tenant_id FROM agent_guardrail_rule_status '
        "WHERE agent_id = :a",
        a=agent.id,
    )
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
    assert assistant.guardrails == {} and deleted.guardrails == {}
    assert "guardrails" not in assistant_v1.payload
    assert "guardrails" not in deleted_v1.payload


async def test_a_version_of_its_own_converts_from_its_own_narrowing(
    conn: AsyncConnection,
) -> None:
    """A pinned older version keeps its own (stricter) settings."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    _agent, v1 = await _seed(db, tenant)
    older = {"tools": {"mail": {"enabled": True, "read": True, "modify": False}}}
    v1.payload = {**v1.payload, "narrowing": older}
    await db.flush()

    await conn.run_sync(_upgrade)
    await db.refresh(v1)
    assert v1.payload["guardrails"] == _expected(older)
    assert v1.payload["narrowing"] == older


async def test_an_agent_tested_before_is_still_tested_after(conn: AsyncConnection) -> None:
    """Suites are matched to a configuration by `payload_hash`
    (`gate._draft_suite`, `suites.draft_suite`): both the draft's suite and a
    published version's suite must still match after the backfill."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, version = await _seed(db, tenant)
    old_version_hash = version.payload_hash
    version_suite = await _suite(
        db, agent, _legacy_payload(agent), old_version_hash, version=version
    )
    agent.mission = "edited draft"
    await db.flush()
    draft = await snapshot_agent(db, agent)
    del draft["guardrails"]  # frozen before 0161 added it
    draft_suite_row = await _suite(db, agent, draft, payload_hash(draft))
    assert await draft_suite(db, agent) is None  # the draft carries `guardrails: {}`

    await conn.run_sync(_upgrade)
    for row in (agent, version, version_suite, draft_suite_row):
        await db.refresh(row)

    assert version_suite.payload["guardrails"] == agent.guardrails
    assert draft_suite_row.payload["guardrails"] == agent.guardrails
    assert draft_suite_row.payload["narrowing"] == NARROWING
    assert version_suite.payload_hash == version.payload_hash
    found = await _draft_suite(db, agent.id, version.payload_hash)
    assert found is not None and found.id == version_suite.id
    current = await draft_suite(db, agent)
    assert current is not None and current.id == draft_suite_row.id


async def test_downgrade_restores_every_payload_and_drops_the_rules(
    conn: AsyncConnection,
) -> None:
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, version = await _seed(db, tenant)
    suite = await _suite(db, agent, _legacy_payload(agent), b"\x01" * 32)
    before = (
        copy.deepcopy(version.payload),
        version.payload_hash,
        copy.deepcopy(suite.payload),
        suite.payload_hash,
    )

    await conn.run_sync(_upgrade)
    await conn.run_sync(_downgrade)
    await conn.run_sync(_downgrade)  # idempotent
    for row in (agent, version, suite):
        await db.refresh(row)

    assert agent.guardrails == {}
    assert agent.narrowing == NARROWING
    assert (version.payload, version.payload_hash, suite.payload, suite.payload_hash) == before
    statuses = await _rows(
        conn, "SELECT 1 FROM agent_guardrail_rule_status WHERE agent_id = :a", a=agent.id
    )
    assert statuses == []


# -- rollback (`apply_payload`) ---------------------------------------------------


async def _agent(db: AsyncSession, tenant: uuid.UUID, **extra: Any) -> m.Agent:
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
        **extra,
    )
    db.add(agent)
    await db.flush()
    return agent


async def _statuses(db: AsyncSession, agent: m.Agent) -> list[tuple[str, str, str]]:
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
    return sorted((r.rule_id, r.rule_hash, r.check) for r in rows)


async def test_rollback_to_pre_migration_version_converts(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        old = {
            **(await snapshot_agent(db, agent)),
            "mission": "then",
            "definition": DEFINITION,
            "narrowing": NARROWING,
        }
        del old["guardrails"]

        await apply_payload(db, agent, old)

        expected = parse_guardrails(_expected(), strict=True)
        assert agent.mission == "then"
        assert agent.guardrails == _expected()
        assert agent.narrowing == NARROWING  # kept, not reduced
        assert await _statuses(db, agent) == sorted(
            (r.id, rule_hash(r), "checkable") for r in expected.rules
        )

        # Applying it again finds the rows already there.
        await apply_payload(db, agent, old)
        await db.flush()


async def test_rollback_to_a_payload_without_narrowing_keeps_the_rules(
    app_session: AppSessionFactory,
) -> None:
    """Neither `guardrails` nor `narrowing`: nothing says what the rules
    were, so the working copy's stay."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, narrowing=copy.deepcopy(NARROWING))
        payload = {"mission": "then", "definition": DEFINITION}
        await apply_payload(db, agent, payload)
        assert agent.guardrails == {"basic": "selbststaendig", "rules": []}
        assert await _statuses(db, agent) == []


async def test_rollback_of_the_assistant_converts_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, is_tenant_assistant=True)
        payload = {"mission": "then", "definition": DEFINITION, "narrowing": NARROWING}
        await apply_payload(db, agent, payload)
        assert agent.guardrails == {"basic": "selbststaendig", "rules": []}
        assert await _statuses(db, agent) == []


async def test_rollback_to_a_version_with_rules_keeps_them(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        payload = {**(await snapshot_agent(db, agent)), "narrowing": NARROWING, "guardrails": {}}
        await apply_payload(db, agent, payload)
        assert agent.guardrails == {}
        assert agent.narrowing == NARROWING


async def test_downgrade_keeps_rules_it_did_not_write(conn: AsyncConnection) -> None:
    """Only what the upgrade wrote goes: an agent whose rules changed after
    it, an agent with a rule-less set of its own, and a status row that was
    there before all stay."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    changed, _v1 = await _seed(db, tenant)
    own, _v2 = await _seed(db, tenant)
    own.guardrails = {"basic": "ausgewogen", "rules": []}
    await db.flush()
    await conn.execute(
        sa.text(
            "INSERT INTO agent_guardrail_rule_status "
            '(id, tenant_id, agent_id, rule_id, rule_hash, "check") '
            "VALUES (:i, :t, :a, 'm-000000000000', 'h', 'pending')"
        ),
        {"i": uuid.uuid4(), "t": tenant, "a": changed.id},
    )

    await conn.run_sync(_upgrade)
    await db.refresh(changed)
    changed.guardrails = {**changed.guardrails, "basic": "selbststaendig"}
    await db.flush()
    await conn.run_sync(_downgrade)
    for row in (changed, own):
        await db.refresh(row)

    assert changed.guardrails["basic"] == "selbststaendig"
    assert changed.guardrails["rules"]
    assert own.guardrails == {"basic": "ausgewogen", "rules": []}
    left = await _rows(
        conn,
        "SELECT rule_id FROM agent_guardrail_rule_status WHERE agent_id = :a",
        a=changed.id,
    )
    assert [r.rule_id for r in left] == ["m-000000000000"]


# -- connection confirmations ------------------------------------------------------


async def _fingerprints(db: AsyncSession, agent: m.Agent, version_id: Any) -> tuple[Any, ...]:
    from oc8.connections.access import binding_fingerprint
    from oc8.connections.confirmation import split_fingerprint

    split = await split_fingerprint(db, agent, "mail", version_id=version_id)
    return (
        split.core,
        split.grant,
        await binding_fingerprint(db, agent, "mail", version_id=version_id),
        await binding_fingerprint(db, agent, "mail", version_id=version_id, legacy=True),
    )


async def test_confirmations_stamped_before_hold_after_backfill_and_rollback(
    conn: AsyncConnection,
) -> None:
    """A confirmation stamped on a pre-rules payload (`guardrails` absent
    from the version, `{}` on the row) still holds once 0162 added rules and
    once a rollback converted a pre-rules payload: both the split
    fingerprint and the legacy digest, for the pinned version and for the
    working copy."""
    tenant = uuid.uuid4()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    agent, version = await _seed(db, tenant)
    before = {v: await _fingerprints(db, agent, v) for v in (version.id, None)}

    await conn.run_sync(_upgrade)
    await db.refresh(agent)
    await db.refresh(version)
    assert agent.guardrails != {}
    assert {v: await _fingerprints(db, agent, v) for v in (version.id, None)} == before

    await apply_payload(db, agent, _legacy_payload(agent))
    await db.flush()
    assert {v: await _fingerprints(db, agent, v) for v in (version.id, None)} == before
