"""0182: the seat toggle `org_member_department.flow_manage` and a flow
version's owning department `flow_version.department_id`, backfilled from
`spec.trigger.from_department_id` when that names a live, non-personal
department of the version's own tenant -- NULL otherwise."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _dsn(pg_url: str) -> str:
    return pg_url.replace("+psycopg", "")


def _columns(dsn: str, table: str) -> dict[str, tuple[str, str | None]]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT column_name, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = %s",
            (table,),
        ).fetchall()
    return {str(name): (str(nullable), default) for name, nullable, default in rows}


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


def _department(
    conn: psycopg.Connection[tuple[object, ...]],
    tenant: uuid.UUID,
    *,
    archived: bool = False,
    personal: bool = False,
) -> uuid.UUID:
    dept = uuid.uuid4()
    owner = None
    if personal:
        owner = uuid.uuid4()
        conn.execute(
            "INSERT INTO org_member (id, tenant_id, subject, subject_uuid, created_at, "
            "updated_at) VALUES (%s, %s, %s, %s, now(), now())",
            (owner, tenant, f"s{owner.hex[:8]}", uuid.uuid4()),
        )
    conn.execute(
        "INSERT INTO department (id, tenant_id, name, frame, presentation, "
        "prompt_caching_enabled, created_at, updated_at, kind, owner_member_id, deleted_at) "
        "VALUES (%s, %s, %s, %s, '{}', true, now(), now(), %s, %s, "
        "CASE WHEN %s THEN now() END)",
        (
            dept,
            tenant,
            f"D{dept.hex[:8]}",
            '{"closed": true}' if personal else "{}",
            "personal" if personal else "standard",
            owner,
            archived,
        ),
    )
    return dept


def _version(
    conn: psycopg.Connection[tuple[object, ...]], tenant: uuid.UUID, from_department: object
) -> uuid.UUID:
    flow, version = uuid.uuid4(), uuid.uuid4()
    spec: dict[str, object] = {"id": "f", "version": "1.0.0", "stages": []}
    if from_department is not None:
        spec["trigger"] = {"event": "e", "from_department_id": from_department}
    conn.execute(
        "INSERT INTO flow (id, tenant_id, name) VALUES (%s, %s, %s)",
        (flow, tenant, f"f{flow.hex[:8]}"),
    )
    conn.execute(
        "INSERT INTO flow_version (id, tenant_id, flow_id, semver, spec, artifact_hash) "
        "VALUES (%s, %s, %s, '1.0.0', %s::jsonb, '\\x00')",
        (version, tenant, flow, json.dumps(spec)),
    )
    return version


def _department_of(dsn: str, version: uuid.UUID) -> uuid.UUID | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT department_id FROM flow_version WHERE id = %s", (version,)
        ).fetchone()
    assert row is not None
    return row[0]  # type: ignore[return-value]


def test_0182_upgrade_downgrade(pg_url: str) -> None:
    dsn = _dsn(pg_url)
    cfg = _cfg()
    command.downgrade(cfg, "0181")
    try:
        assert "flow_manage" not in _columns(dsn, "org_member_department")
        assert "department_id" not in _columns(dsn, "flow_version")
        assert "ix_flow_version_department_id" not in _indexes(dsn, "flow_version")
    finally:
        command.upgrade(cfg, "head")
    nullable, default = _columns(dsn, "org_member_department")["flow_manage"]
    assert nullable == "NO" and default == "false"
    assert _columns(dsn, "flow_version")["department_id"][0] == "YES"
    assert "ix_flow_version_department_id" in _indexes(dsn, "flow_version")
    with psycopg.connect(dsn) as conn:
        fk = conn.execute(
            "SELECT confdeltype FROM pg_constraint WHERE conname = 'fk_flow_version_department_id'"
        ).fetchone()
    assert fk is not None and fk[0] == "n", "the FK sets NULL when a department row goes"


def test_0182_backfills_only_a_usable_department(pg_url: str) -> None:
    dsn = _dsn(pg_url)
    cfg = _cfg()
    command.downgrade(cfg, "0181")
    try:
        with psycopg.connect(dsn) as conn:
            tenant, other = _tenant(conn), _tenant(conn)
            live = _department(conn, tenant)
            archived = _department(conn, tenant, archived=True)
            personal = _department(conn, tenant, personal=True)
            foreign = _department(conn, other)
            versions = {
                "live": (_version(conn, tenant, str(live)), live),
                # Every spelling pydantic's UUID parses: a published spec
                # may hold any of them.
                "no_dashes": (_version(conn, tenant, live.hex), live),
                "upper": (_version(conn, tenant, str(live).upper()), live),
                "braces": (_version(conn, tenant, "{" + str(live) + "}"), live),
                "urn": (_version(conn, tenant, live.urn), live),
                "archived": (_version(conn, tenant, str(archived)), None),
                "personal": (_version(conn, tenant, str(personal)), None),
                "foreign": (_version(conn, tenant, str(foreign)), None),
                "missing": (_version(conn, tenant, str(uuid.uuid4())), None),
                "not_a_uuid": (_version(conn, tenant, "vertrieb"), None),
                "not_a_string": (_version(conn, tenant, 42), None),
                "no_trigger": (_version(conn, tenant, None), None),
            }
            conn.commit()
    finally:
        command.upgrade(cfg, "head")
    found = {name: _department_of(dsn, version) for name, (version, _) in versions.items()}
    assert found == {name: expected for name, (_, expected) in versions.items()}


def test_0182_rerun_converges(pg_url: str) -> None:
    """Stamped below 0182 with its columns already in place (a half-applied
    deploy), the upgrade runs again without error and keeps the backfill."""
    dsn = _dsn(pg_url)
    cfg = _cfg()
    with psycopg.connect(dsn) as conn:
        tenant = _tenant(conn)
        live = _department(conn, tenant)
        version = _version(conn, tenant, str(live))
        conn.commit()
    # Inserted after the upgrade, so the column is NULL until a run fills it.
    assert _department_of(dsn, version) is None
    command.stamp(cfg, "0181")
    command.upgrade(cfg, "head")
    assert _department_of(dsn, version) == live
    command.stamp(cfg, "0181")
    command.upgrade(cfg, "head")
    assert _department_of(dsn, version) == live


def test_0182_bounds_its_lock_wait() -> None:
    import importlib.util
    import inspect

    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    path = versions / "0182_flow_department.py"
    spec = importlib.util.spec_from_file_location("m0182", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.upgrade)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.downgrade)
