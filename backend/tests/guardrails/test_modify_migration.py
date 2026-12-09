"""Migration 0166 types old template `write`/`send` into `modify` on
department frames (and narrowings), and lifts the migrated `never` change
rules 0164 wrote because of the old reading -- on the agent row, its
versions and its test suites. A rule a person edited stays, a tested agent
stays tested, confirmation fingerprints keep their `core` and digest, and
the downgrade restores every row exactly. Each test runs inside a
transaction that is rolled back."""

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
from oc8.guardrails.legacy import rules_from_legacy

pytestmark = pytest.mark.asyncio

_VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"

#: As `crm_vertrieb_agent` instantiated a department before its frame was typed.
CRM_ODOO = {"enabled": True, "read": True, "write": True, "send": True, "approval_eur": 3000}
OPEN = {"enabled": True, "read": True, "modify": True}
FRAME = {"tools": {"odoo": CRM_ODOO, "mail": OPEN}, "memory": {"department": ["read"]}}
DEFINITION = {"autonomy": "default", "max_steps": 7}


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


def _never_change_id(frame: dict[str, Any] = FRAME) -> str:
    """The id of the `never` change rule 0164 writes for odoo under `frame`."""
    gs = rules_from_legacy(
        frame=frame,
        narrowing={},
        definition=DEFINITION,
        agent_threshold_eur=None,
        admin_frame=False,
    )
    [rule] = [
        r
        for r in gs.rules
        if r.state == "never" and r.scope.connection == "odoo" and r.scope.kind == "change"
    ]
    return rule.id


async def _seed(
    db: AsyncSession, tenant: uuid.UUID, frame: dict[str, Any] = FRAME
) -> dict[str, Any]:
    """A CRM-template department from before the frame was typed, an agent
    hired into it before rules, with a version, a suite of that version, a
    suite of its own and a confirmed binding on odoo."""
    dept = m.Department(
        tenant_id=tenant,
        name=f"CRM-{uuid.uuid4().hex}",
        frame=copy.deepcopy(frame),
        frame_capa_defaults={"tools": copy.deepcopy(frame["tools"])},
    )
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        mission="m",
        definition=copy.deepcopy(DEFINITION),
        narrowing={"tools": {"odoo": {**OPEN, "connection_id": "c-1"}}},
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
    access = m.AgentToolAccess(tenant_id=tenant, agent_id=agent.id, tool_key="odoo", mode="user")
    db.add(access)
    await db.flush()
    return {"dept": dept, "agent": agent, "version": version, "suites": suites, "access": access}


async def _refresh(db: AsyncSession, world: dict[str, Any]) -> None:
    for key in ("dept", "agent", "version", "access"):
        await db.refresh(world[key])
    for suite in world["suites"]:
        await db.refresh(suite)


async def _to_0165(conn: AsyncConnection, db: AsyncSession, world: dict[str, Any]) -> None:
    """The state 0166 finds: 0164's rules, 0165's strip."""
    await conn.run_sync(_run("0164", "upgrade"))
    await conn.run_sync(_run("0165", "upgrade"))
    await _refresh(db, world)


def _rule_ids(guardrails: Any) -> list[str]:
    return [r["id"] for r in (guardrails or {}).get("rules", [])]


def _state(world: dict[str, Any]) -> Any:
    dept, agent, version = world["dept"], world["agent"], world["version"]
    return (
        copy.deepcopy((dept.frame, dept.frame_capa_defaults)),
        copy.deepcopy((agent.narrowing, agent.definition, agent.guardrails)),
        copy.deepcopy((version.payload, bytes(version.payload_hash))),
        [copy.deepcopy((s.payload, bytes(s.payload_hash))) for s in world["suites"]],
    )


async def test_upgrade_gives_the_department_modify_and_lifts_the_migrated_never(
    conn: AsyncConnection,
) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await _to_0165(conn, db, world)
    agent, version = world["agent"], world["version"]
    never = _never_change_id()
    assert never in _rule_ids(agent.guardrails)
    assert never in _rule_ids(version.payload["guardrails"])
    others = [r for r in agent.guardrails["rules"] if r["id"] != never]
    assert (await draft_status(db, agent)).dirty is False

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)

    typed = {"enabled": True, "read": True, "approval_eur": 3000, "modify": True}
    assert world["dept"].frame == {**FRAME, "tools": {"odoo": typed, "mail": OPEN}}
    assert world["dept"].frame_capa_defaults == {"tools": {"odoo": typed, "mail": OPEN}}
    # Only the never is lifted; the 3000 EUR approval rule stays.
    assert agent.guardrails["rules"] == others
    assert agent.guardrails["basic"] == "ausgewogen"
    assert version.payload["guardrails"] == agent.guardrails
    assert version.payload["_meta"]["rolled_back_from"] == 3
    stored = {k: v for k, v in version.payload.items() if k != "_meta"}
    assert version.payload_hash == payload_hash(stored)
    assert (await draft_status(db, agent)).dirty is False
    # A suite of the version takes its new hash; a suite of its own, its own.
    first, other = world["suites"]
    assert first.payload_hash == version.payload_hash
    assert never not in _rule_ids(other.payload["guardrails"])
    assert other.payload_hash == payload_hash(
        {k: v for k, v in other.payload.items() if k != "_meta"}
    )
    assert await _draft_suite(db, agent.id, version.payload_hash) is not None
    assert await draft_suite(db, agent) is not None


async def test_an_explicit_modify_false_stays_and_so_does_its_never(
    conn: AsyncConnection,
) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    frame = {"tools": {"odoo": {**CRM_ODOO, "modify": False}}}
    world = await _seed(db, uuid.uuid4(), frame)
    await _to_0165(conn, db, world)
    rules = copy.deepcopy(world["agent"].guardrails)

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)

    assert world["dept"].frame["tools"]["odoo"] == {
        "enabled": True,
        "read": True,
        "modify": False,
        "approval_eur": 3000,
    }
    assert world["agent"].guardrails == rules


async def test_a_rule_a_person_edited_stays(conn: AsyncConnection) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    edited = await _seed(db, uuid.uuid4())
    unaccepted = await _seed(db, uuid.uuid4())
    retexted = await _seed(db, uuid.uuid4())
    for world in (edited, unaccepted, retexted):
        await _to_0165(conn, db, world)
    never = _never_change_id()

    def change(world: dict[str, Any], **fields: Any) -> None:
        agent = world["agent"]
        gs = copy.deepcopy(agent.guardrails)
        for rule in gs["rules"]:
            if rule["id"] == never:
                rule.update(fields)
        agent.guardrails = gs

    change(edited, state="approval", origin="user")
    change(unaccepted, accepted=False)
    change(retexted, text="Nie Daten in Odoo ändern")
    await db.flush()
    kept = {id(w): copy.deepcopy(w["agent"].guardrails) for w in (edited, unaccepted, retexted)}

    await conn.run_sync(_run("0166", "upgrade"))
    for world in (edited, unaccepted, retexted):
        await _refresh(db, world)
        assert world["agent"].guardrails == kept[id(world)]
        # The published version still holds 0164's rule unchanged: lifted there.
        assert never not in _rule_ids(world["version"].payload["guardrails"])


async def test_downgrade_restores_every_row_exactly(conn: AsyncConnection) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await _to_0165(conn, db, world)
    before = _state(world)
    statuses_before = (
        await conn.execute(
            sa.text(
                "SELECT rule_id, rule_hash FROM agent_guardrail_rule_status "
                "WHERE agent_id = :a ORDER BY rule_id, rule_hash"
            ),
            {"a": world["agent"].id},
        )
    ).all()

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)
    assert _state(world) != before
    await conn.run_sync(_run("0166", "downgrade"))
    await _refresh(db, world)

    assert _state(world) == before
    statuses_after = (
        await conn.execute(
            sa.text(
                "SELECT rule_id, rule_hash FROM agent_guardrail_rule_status "
                "WHERE agent_id = :a ORDER BY rule_id, rule_hash"
            ),
            {"a": world["agent"].id},
        )
    ).all()
    assert statuses_after == statuses_before
    has_table = (
        await conn.execute(sa.text("SELECT to_regclass('guardrail_modify_legacy') IS NOT NULL"))
    ).scalar()
    assert not has_table


async def test_upgrade_twice_changes_nothing_more(conn: AsyncConnection) -> None:
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await _to_0165(conn, db, world)
    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)
    once = _state(world)
    backups = (await conn.execute(sa.text("SELECT count(*) FROM guardrail_modify_legacy"))).scalar()

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)

    assert _state(world) == once
    again = (await conn.execute(sa.text("SELECT count(*) FROM guardrail_modify_legacy"))).scalar()
    assert again == backups


async def test_a_narrowing_with_write_send_is_typed_too(conn: AsyncConnection) -> None:
    """An agent 0165 did not strip (here: a deleted one) keeps its own
    narrowing, typed; an explicit `modify` stays."""
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    agent = world["agent"]
    agent.narrowing = {
        "tools": {
            "odoo": {"enabled": True, "read": True, "send": True},
            "mail": {"enabled": True, "write": True, "modify": False},
        }
    }
    agent.deleted_at = sa.func.now()
    await db.flush()

    await conn.run_sync(_run("0166", "upgrade"))
    await db.refresh(agent)

    assert agent.narrowing == {
        "tools": {
            "odoo": {"enabled": True, "read": True, "modify": True},
            "mail": {"enabled": True, "modify": False},
        }
    }


async def _fingerprints(db: AsyncSession, agent: m.Agent, version_id: Any) -> tuple[Any, ...]:
    from oc8.connections.access import binding_fingerprint
    from oc8.connections.confirmation import split_fingerprint

    split = await split_fingerprint(db, agent, "odoo", version_id=version_id)
    return (
        split.core,
        {k: v for k, v in split.grant.items() if k != "rules"},
        await binding_fingerprint(db, agent, "odoo", version_id=version_id),
        await binding_fingerprint(db, agent, "odoo", version_id=version_id, legacy=True),
    )


async def _stamp(db: AsyncSession, world: dict[str, Any]) -> None:
    from oc8.connections.access import binding_fingerprint
    from oc8.connections.confirmation import split_fingerprint

    agent, version, access = world["agent"], world["version"], world["access"]
    split = await split_fingerprint(db, agent, "odoo", version_id=version.id)
    access.binding_split = split.to_json()
    access.binding_fingerprint = await binding_fingerprint(db, agent, "odoo", version_id=version.id)
    await db.flush()


async def _holds(db: AsyncSession, world: dict[str, Any]) -> bool:
    from oc8.connections.confirmation import confirmation_holds

    access = world["access"]
    return await confirmation_holds(
        db,
        world["agent"],
        "odoo",
        version_id=world["version"].id,
        digest=access.binding_fingerprint,
        split=access.binding_split,
    )


async def test_fingerprints_keep_their_core_and_a_lifted_never_breaks_the_confirmation(
    conn: AsyncConnection,
) -> None:
    """The `core`, the grant's `tools` and `frame`, and both digests read the
    department and narrowing as they were. The grant's `rules` read as the
    agent runs: a lifted never is a loosening, so the person confirms again
    -- the owner asked for the loosening (migration docstring)."""
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await _to_0165(conn, db, world)
    agent, version = world["agent"], world["version"]
    await _stamp(db, world)
    assert await _holds(db, world)
    before = {v: await _fingerprints(db, agent, v) for v in (version.id, None)}

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)

    assert {v: await _fingerprints(db, agent, v) for v in (version.id, None)} == before
    assert not await _holds(db, world)


async def test_a_confirmation_holds_where_nothing_was_lifted(conn: AsyncConnection) -> None:
    """A person edited the never: the rules do not loosen, the department's
    typed frame is read as it was, so the confirmation keeps holding."""
    db = AsyncSession(bind=conn, expire_on_commit=False)
    world = await _seed(db, uuid.uuid4())
    await _to_0165(conn, db, world)
    agent, version = world["agent"], world["version"]
    never = _never_change_id()
    # The person's own rule, in the working copy and the published version.
    gs = copy.deepcopy(agent.guardrails)
    for rule in gs["rules"]:
        if rule["id"] == never:
            rule["origin"] = "user"
    agent.guardrails = gs
    payload = {**version.payload, "guardrails": gs}
    version.payload = payload
    version.payload_hash = payload_hash({k: v for k, v in payload.items() if k != "_meta"})
    await db.flush()
    await _stamp(db, world)
    assert await _holds(db, world)
    before = {v: await _fingerprints(db, agent, v) for v in (version.id, None)}

    await conn.run_sync(_run("0166", "upgrade"))
    await _refresh(db, world)

    assert world["dept"].frame["tools"]["odoo"]["modify"] is True
    assert never in _rule_ids(version.payload["guardrails"])
    assert {v: await _fingerprints(db, agent, v) for v in (version.id, None)} == before
    assert await _holds(db, world)


async def test_the_chain_runs_through_0166() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(_VERSIONS.parents[1] / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1
    assert "0166" in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}
