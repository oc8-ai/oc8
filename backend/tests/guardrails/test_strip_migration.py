"""Migration 0165 takes the old guardrail settings out of the narrowing and
definition -- on the agent row, its versions and its test suites -- once
0164 put them into rules. It keeps every confirmation holding, keeps a
tested agent tested, and its downgrade restores every row exactly. Each
test runs inside a transaction that is rolled back."""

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
from oc8.agents.versioning import draft_status, payload_hash
from oc8.guardrails.legacy_strip import restore, strip

pytestmark = pytest.mark.asyncio

_VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"

OPEN = {"enabled": True, "read": True, "modify": True}
FRAME = {"tools": {"mail": {**OPEN, "approval_eur": 500}, "odoo": OPEN}}
NARROWING = {
    "tools": {
        "mail": {
            **OPEN,
            "modify": False,
            "connection_id": "c-1",
            "approval_actions": ["mail_send"],
            "only": ["mail_read", "mail_send"],
            "limits": [{"tools": ["mail_send"], "max": 3, "per": "day"}],
        },
        "odoo": {"enabled": False, "read": True, "modify": True},
    },
    "memory": {"department": ["read"]},
}
DEFINITION = {"autonomy": "autonomous", "b5_grants": ["outward"], "max_steps": 7}


def _module(name: str) -> Any:
    [path] = _VERSIONS.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"oc8_migration_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(name: str, step: str) -> Any:
    def run(sync_conn: sa.Connection) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(_module(name), step)()

    return run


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


def _payload(agent: m.Agent) -> dict[str, Any]:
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


async def _seed(db: AsyncSession, tenant: uuid.UUID) -> dict[str, Any]:
    """An agent from before rules with a version, a suite of that version,
    a suite of its own and a confirmed binding; then 0164's rules."""
    dept = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex}", frame=FRAME)
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="A",
        mission="m",
        definition=copy.deepcopy(DEFINITION),
        narrowing=copy.deepcopy(NARROWING),
        presentation={"approval_value_eur": 800},
    )
    db.add(agent)
    await db.flush()
    payload = _payload(agent)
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
    own = {**payload, "mission": "other"}
    suites = []
    for body, digest in ((payload, payload_hash(payload)), (own, payload_hash(own))):
        suite = m.AgentTestSuiteRun(
            tenant_id=tenant,
            agent_id=agent.id,
            agent_version_id=version.id,
            payload=copy.deepcopy(body),
            payload_hash=digest,
            state="done",
            passed=1,
        )
        db.add(suite)
        suites.append(suite)
    access = m.AgentToolAccess(tenant_id=tenant, agent_id=agent.id, tool_key="mail", mode="user")
    db.add(access)
    await db.flush()
    return {"agent": agent, "version": version, "suites": suites, "access": access}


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


async def _refresh(db: AsyncSession, world: dict[str, Any]) -> None:
    for key in ("agent", "version", "access"):
        await db.refresh(world[key])
    for suite in world["suites"]:
        await db.refresh(suite)


async def test_strip_leaves_assignment_and_keeps_versions_and_suites_in_step(
    conn: AsyncConnection,
) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await conn.run_sync(_run("0164", "upgrade"))
    await _refresh(db, world)
    agent, version = world["agent"], world["version"]
    assert agent.guardrails["rules"]
    assert (await draft_status(db, agent)).dirty is False
    assert await _draft_suite(db, agent.id, version.payload_hash) is not None
    assert await draft_suite(db, agent) is not None
    rules_before = copy.deepcopy(agent.guardrails)

    await conn.run_sync(_run("0165", "upgrade"))
    await _refresh(db, world)

    assert agent.narrowing == {
        "tools": {
            "mail": {**OPEN, "connection_id": "c-1"},
            "odoo": {"enabled": False, "read": True, "modify": True},
        },
        "memory": {"department": ["read"]},
    }
    assert agent.definition == {"max_steps": 7}
    assert agent.guardrails == rules_before
    assert version.payload["narrowing"] == agent.narrowing
    assert version.payload["definition"] == agent.definition
    assert version.payload["_meta"]["rolled_back_from"] == 3
    stored = {k: v for k, v in version.payload.items() if k != "_meta"}
    assert version.payload_hash == payload_hash(stored)
    assert (await draft_status(db, agent)).dirty is False
    # A suite of the version takes its new hash; a suite of its own, its own.
    first, other = world["suites"]
    assert first.payload_hash == version.payload_hash
    assert other.payload_hash == payload_hash(
        {k: v for k, v in other.payload.items() if k != "_meta"}
    )
    assert "autonomy" not in other.payload["definition"]
    # Tested before, tested after.
    assert await _draft_suite(db, agent.id, version.payload_hash) is not None
    assert await draft_suite(db, agent) is not None


async def test_strip_keeps_every_confirmation_holding(conn: AsyncConnection) -> None:
    from oc8.connections.confirmation import confirmation_holds, split_fingerprint

    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await conn.run_sync(_run("0164", "upgrade"))
    await _refresh(db, world)
    agent, version, access = world["agent"], world["version"], world["access"]
    before = {v: await _fingerprints(db, agent, v) for v in (version.id, None)}
    # A stamp from before rules counted in the grant: no `rules` part.
    split = (await split_fingerprint(db, agent, "mail", version_id=version.id)).to_json()
    del split["grant"]["rules"]
    access.binding_split = split
    access.binding_fingerprint = before[version.id][2]
    await db.flush()
    assert not await confirmation_holds(
        db, agent, "mail", version_id=version.id, digest=before[version.id][2], split=split
    )

    await conn.run_sync(_run("0165", "upgrade"))
    await _refresh(db, world)

    assert agent.definition == {"max_steps": 7}
    assert {v: await _fingerprints(db, agent, v) for v in (version.id, None)} == before
    assert access.binding_split["grant"]["rules"] == before[version.id][1]["rules"]
    assert await confirmation_holds(
        db,
        agent,
        "mail",
        version_id=version.id,
        digest=access.binding_fingerprint,
        split=access.binding_split,
    )


async def test_downgrade_restores_every_row_exactly(conn: AsyncConnection) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await conn.run_sync(_run("0164", "upgrade"))
    await _refresh(db, world)
    access = world["access"]
    access.binding_split = {"v": 1, "core": "c", "grant": {"tools": {}}}
    await db.flush()

    def state() -> Any:
        agent, version = world["agent"], world["version"]
        return (
            copy.deepcopy((agent.narrowing, agent.definition, agent.guardrails)),
            copy.deepcopy((version.payload, bytes(version.payload_hash))),
            [copy.deepcopy((s.payload, bytes(s.payload_hash))) for s in world["suites"]],
            copy.deepcopy(access.binding_split),
        )

    before = state()
    await conn.run_sync(_run("0165", "upgrade"))
    await _refresh(db, world)
    assert state() != before
    assert "rules" in access.binding_split["grant"]
    await conn.run_sync(_run("0165", "downgrade"))
    await _refresh(db, world)
    assert state() == before
    has_table = (
        await conn.execute(sa.text("SELECT to_regclass('agent_guardrail_legacy') IS NOT NULL"))
    ).scalar()
    assert not has_table


async def test_an_agent_without_rules_keeps_its_settings(conn: AsyncConnection) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await conn.run_sync(_run("0165", "upgrade"))  # 0164 has not run: no rules
    await _refresh(db, world)
    assert world["agent"].narrowing == NARROWING
    assert world["agent"].definition == DEFINITION
    assert world["version"].payload["narrowing"] == NARROWING


def test_restore_inverts_strip_and_keeps_later_changes() -> None:
    closed = {"closed": True, "tools": {"mail": {**OPEN, "modify": False, "approval_eur": 50}}}
    for frame in (FRAME, closed, {}):
        narrowing, definition = strip(NARROWING, DEFINITION, frame)
        backup = {"narrowing": NARROWING, "definition": DEFINITION, "stripped_narrowing": narrowing}
        assert restore(narrowing, definition, backup) == (NARROWING, DEFINITION)
    narrowing, definition = strip(NARROWING, DEFINITION, FRAME)
    backup = {"narrowing": NARROWING, "definition": DEFINITION, "stripped_narrowing": narrowing}
    changed = copy.deepcopy(narrowing)
    changed["tools"]["odoo"]["enabled"] = True
    changed["tools"]["crm"] = OPEN
    restored, _ = restore(changed, {**definition, "autonomy": "default"}, backup)
    # A later change keeps its own assignment over the old fields; a new key stays.
    assert restored["tools"]["odoo"] == {"enabled": True, "read": True, "modify": True}
    assert restored["tools"]["crm"] == OPEN
    assert restored["tools"]["mail"] == NARROWING["tools"]["mail"]
    # The closed frame's rights and threshold stand in for the agent's own.
    stripped, _ = strip(NARROWING, {}, closed)
    assert stripped["tools"]["mail"] == {
        "enabled": True,
        "read": True,
        "modify": False,
        "approval_eur": 50,
        "connection_id": "c-1",
    }


async def test_0166_follows_0165() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(_VERSIONS.parents[1] / "alembic.ini")))
    revision = script.get_revision("0166")
    assert revision is not None and revision.down_revision == "0165"


async def test_a_null_narrowing_is_backed_up_and_restored_as_null(conn: AsyncConnection) -> None:
    """Review M3: a payload whose narrowing is null keeps it null across the
    strip and its downgrade, and its hash with it."""
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await conn.run_sync(_run("0164", "upgrade"))
    await _refresh(db, world)
    version = world["version"]
    payload = {**version.payload, "narrowing": None}
    version.payload = payload
    version.payload_hash = payload_hash({k: v for k, v in payload.items() if k != "_meta"})
    await db.flush()
    before = (copy.deepcopy(version.payload), bytes(version.payload_hash))

    await conn.run_sync(_run("0165", "upgrade"))
    await db.refresh(version)
    assert version.payload["narrowing"] is None
    assert "autonomy" not in version.payload["definition"]
    stored = {k: v for k, v in version.payload.items() if k != "_meta"}
    assert version.payload_hash == payload_hash(stored)
    await conn.run_sync(_run("0165", "downgrade"))
    await db.refresh(version)
    assert (version.payload, bytes(version.payload_hash)) == before
