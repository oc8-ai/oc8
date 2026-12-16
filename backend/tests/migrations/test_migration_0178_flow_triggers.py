"""0178: a trigger may target a flow (`trigger.flow_id`), and a flow run
records the trigger that started it (`flow_run.trigger_key`,
`flow_run.started_by_trigger_id`)."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _dsn(pg_url: str) -> str:
    return pg_url.replace("+psycopg", "")


def _columns(dsn: str, table: str) -> dict[str, str]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = %s",
            (table,),
        ).fetchall()
    return {str(name): str(nullable) for name, nullable in rows}


def _indexes(dsn: str, table: str) -> set[str]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = %s", (table,))
        return {str(row[0]) for row in rows.fetchall()}


def _tenant(conn: psycopg.Connection[tuple[object, ...]]) -> uuid.UUID:
    tenant = uuid.uuid4()
    conn.execute(
        "INSERT INTO organization (id, slug, name, tier, region, settings) "
        "VALUES (%s, %s, 'T', 'standard', 'eu', '{}'::jsonb)",
        (tenant, f"t{tenant.hex[:8]}"),
    )
    return tenant


def _insert_trigger(
    conn: psycopg.Connection[tuple[object, ...]],
    tenant: uuid.UUID,
    *,
    kind: str,
    agent_id: uuid.UUID | None,
    flow_id: uuid.UUID | None,
    task_text: str | None = None,
    source: str = "github",
    credential: uuid.UUID | None = None,
) -> uuid.UUID:
    trigger = uuid.uuid4()
    fields = {
        "cron": ("cron_expression", "0 * * * *"),
        "webhook": ("webhook_token", uuid.uuid4().hex),
    }
    if kind == "event":
        conn.execute(
            "INSERT INTO trigger (id, tenant_id, agent_id, flow_id, kind, task_text, "
            "event_source, event_type, event_target_credential_id) "
            "VALUES (%s, %s, %s, %s, 'event', %s, %s, 'flow_run.finished', %s)",
            (trigger, tenant, agent_id, flow_id, task_text, source, credential),
        )
        return trigger
    column, value = fields[kind]
    conn.execute(
        f"INSERT INTO trigger (id, tenant_id, agent_id, flow_id, kind, task_text, {column}) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (trigger, tenant, agent_id, flow_id, kind, task_text, value),
    )
    return trigger


def test_0178_upgrade_downgrade(pg_url: str) -> None:
    dsn = _dsn(pg_url)
    cfg = _cfg()
    command.downgrade(cfg, "0177")
    try:
        trigger = _columns(dsn, "trigger")
        assert "flow_id" not in trigger
        assert trigger["agent_id"] == "NO" and trigger["task_text"] == "NO"
        run = _columns(dsn, "flow_run")
        assert "trigger_key" not in run and "started_by_trigger_id" not in run
        assert "finished_at" not in run
    finally:
        command.upgrade(cfg, "head")
    trigger = _columns(dsn, "trigger")
    assert trigger["flow_id"] == "YES"
    assert trigger["agent_id"] == "YES" and trigger["task_text"] == "YES"
    run = _columns(dsn, "flow_run")
    assert run["trigger_key"] == "YES" and run["started_by_trigger_id"] == "YES"
    assert run["finished_at"] == "YES"
    assert {
        "ix_trigger_flow_id",
        "ix_trigger_core_source_agent",
        "ix_trigger_core_source_flow",
    } <= _indexes(dsn, "trigger")
    assert {
        "uq_flow_run_trigger_key",
        "ix_flow_run_started_by_trigger_id",
        "ix_flow_run_finished_at",
    } <= _indexes(dsn, "flow_run")


def test_0178_target_check(pg_url: str) -> None:
    """Exactly one target for a schedule or a webhook; a capa event trigger
    always names its (listening) agent, a flow's core finished-event names
    none and no login; an agent trigger keeps its task text."""
    dsn = _dsn(pg_url)
    agent, flow = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        tenant = _tenant(conn)
        conn.commit()
        # Allowed shapes.
        _insert_trigger(conn, tenant, kind="cron", agent_id=agent, flow_id=None, task_text="t")
        _insert_trigger(conn, tenant, kind="cron", agent_id=None, flow_id=flow)
        _insert_trigger(conn, tenant, kind="webhook", agent_id=None, flow_id=flow)
        _insert_trigger(conn, tenant, kind="event", agent_id=agent, flow_id=flow)
        _insert_trigger(conn, tenant, kind="event", agent_id=None, flow_id=flow, source="core")
        conn.commit()
        refused = [
            # Neither target, or both, on a schedule / webhook.
            {"kind": "cron", "agent_id": None, "flow_id": None, "task_text": "t"},
            {"kind": "cron", "agent_id": agent, "flow_id": flow, "task_text": "t"},
            {"kind": "webhook", "agent_id": agent, "flow_id": flow, "task_text": "t"},
            # A capa event trigger without its listening agent.
            {"kind": "event", "agent_id": None, "flow_id": flow},
            # A core event without an agent never listens on a login, and an
            # agent's own trigger always names its agent.
            {
                "kind": "event",
                "agent_id": None,
                "flow_id": flow,
                "source": "core",
                "credential": uuid.uuid4(),
            },
            {
                "kind": "event",
                "agent_id": None,
                "flow_id": None,
                "task_text": "t",
                "source": "core",
            },
            # An agent trigger without its task.
            {"kind": "cron", "agent_id": agent, "flow_id": None, "task_text": None},
        ]
        for row in refused:
            with pytest.raises(psycopg.errors.CheckViolation):
                _insert_trigger(conn, tenant, **row)  # type: ignore[arg-type]
            conn.rollback()


def test_0178_trigger_key_unique_per_tenant(pg_url: str) -> None:
    dsn = _dsn(pg_url)
    with psycopg.connect(dsn) as conn:
        first, second = _tenant(conn), _tenant(conn)
        flow, version = uuid.uuid4(), uuid.uuid4()
        conn.execute(
            "INSERT INTO flow (id, tenant_id, name) VALUES (%s, %s, %s)",
            (flow, first, f"f{flow.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO flow_version (id, tenant_id, flow_id, semver, spec, artifact_hash) "
            "VALUES (%s, %s, %s, '1.0.0', '{}'::jsonb, '\\x00')",
            (version, first, flow),
        )
        conn.commit()

        def run(tenant: uuid.UUID, key: str | None) -> None:
            conn.execute(
                "INSERT INTO flow_run (id, tenant_id, flow_version_id, status, current_stages, "
                "context, trigger_key) VALUES (%s, %s, %s, 'running', '[]', '{}', %s)",
                (uuid.uuid4(), tenant, version, key),
            )

        run(first, "cron:x:1")
        run(second, "cron:x:1")  # another tenant's same key
        run(first, None)
        run(first, None)  # no key: never deduped
        conn.commit()
        with pytest.raises(psycopg.errors.UniqueViolation):
            run(first, "cron:x:1")
        conn.rollback()


def test_0178_downgrade_removes_flow_triggers(pg_url: str) -> None:
    """A flow trigger cannot survive NOT NULL `agent_id` / `task_text`:
    downgrade deletes it and leaves every agent trigger alone."""
    dsn = _dsn(pg_url)
    agent, flow = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        tenant = _tenant(conn)
        kept = _insert_trigger(
            conn, tenant, kind="cron", agent_id=agent, flow_id=None, task_text="t"
        )
        _insert_trigger(conn, tenant, kind="webhook", agent_id=None, flow_id=flow)
        _insert_trigger(conn, tenant, kind="event", agent_id=agent, flow_id=flow)
    cfg = _cfg()
    command.downgrade(cfg, "0177")
    try:
        with psycopg.connect(dsn) as conn:
            ids = {
                row[0]
                for row in conn.execute(
                    "SELECT id FROM trigger WHERE tenant_id = %s", (tenant,)
                ).fetchall()
            }
        assert ids == {kept}
    finally:
        command.upgrade(cfg, "head")


def test_0178_bounds_its_lock_wait() -> None:
    import importlib.util
    import inspect

    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    path = versions / "0178_flow_triggers.py"
    spec = importlib.util.spec_from_file_location("m0178", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.upgrade)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.downgrade)
    assert "LOSES DATA" in (module.__doc__ or "")
