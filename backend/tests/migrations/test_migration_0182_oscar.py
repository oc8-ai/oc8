"""0182: the Copilot is called Oscar -- every profile, the profile default, and
an Assistant (with its department) still called "oc8 Assistant"."""

from __future__ import annotations

import importlib.util
import inspect
import uuid
from pathlib import Path
from types import ModuleType

import psycopg
from alembic import command
from alembic.config import Config

_VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m0182", _VERSIONS / "0182_oscar.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assistant(
    conn: psycopg.Connection, tenant: uuid.UUID, name: str
) -> tuple[uuid.UUID, uuid.UUID]:
    dept, agent = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        "INSERT INTO department (id, tenant_id, name, frame, presentation, kind, "
        "prompt_caching_enabled, created_at, updated_at) "
        "VALUES (%s, %s, 'oc8 Assistant', '{}', '{}', 'assistant', true, now(), now())",
        (dept, tenant),
    )
    conn.execute(
        "INSERT INTO agent (id, tenant_id, department_id, name, role_title, mission, status, "
        "narrowing, narrowing_overridden_keys, definition, presentation, is_team_lead, "
        "is_tenant_assistant, trust_level, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, '', '', 'running', '{}', '[]', '{}', '{}', true, true, "
        "'first_party', now(), now())",
        (agent, tenant, dept, name),
    )
    return dept, agent


def _profile(conn: psycopg.Connection, tenant: uuid.UUID, name: str | None) -> uuid.UUID:
    pid = uuid.uuid4()
    if name is None:
        conn.execute(
            "INSERT INTO copilot_profile (id, tenant_id, member_id, created_at, updated_at) "
            "VALUES (%s, %s, %s, now(), now())",
            (pid, tenant, uuid.uuid4()),
        )
    else:
        conn.execute(
            "INSERT INTO copilot_profile (id, tenant_id, member_id, display_name, "
            "created_at, updated_at) VALUES (%s, %s, %s, %s, now(), now())",
            (pid, tenant, uuid.uuid4(), name),
        )
    return pid


def _name(conn: psycopg.Connection, table: str, row_id: uuid.UUID) -> str:
    column = "display_name" if table == "copilot_profile" else "name"
    row = conn.execute(f"SELECT {column} FROM {table} WHERE id = %s", (row_id,)).fetchone()
    assert row is not None
    return str(row[0])


def test_0182_renames_to_oscar_and_back(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    shipped, renamed = uuid.uuid4(), uuid.uuid4()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0181")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            dept, agent = _assistant(conn, shipped, "oc8 Assistant")
            _own_dept, own_agent = _assistant(conn, renamed, "Our helper")
            custom = _profile(conn, shipped, "Alfred")
            default = _profile(conn, shipped, None)
            assert _name(conn, "copilot_profile", default) == "Copilot"
        command.upgrade(cfg, "0182")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _name(conn, "agent", agent) == "Oscar"
            assert _name(conn, "department", dept) == "Oscar"
            # An admin's own name for the Assistant stays.
            assert _name(conn, "agent", own_agent) == "Our helper"
            assert _name(conn, "copilot_profile", custom) == "Oscar"
            assert _name(conn, "copilot_profile", default) == "Oscar"
            assert _name(conn, "copilot_profile", _profile(conn, shipped, None)) == "Oscar"
        command.downgrade(cfg, "0181")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _name(conn, "agent", agent) == "oc8 Assistant"
            assert _name(conn, "department", dept) == "oc8 Assistant"
            assert _name(conn, "agent", own_agent) == "Our helper"
            # A member's own old name is not kept anywhere: back to the default.
            assert _name(conn, "copilot_profile", custom) == "Copilot"
            assert _name(conn, "copilot_profile", _profile(conn, shipped, None)) == "Copilot"
    finally:
        command.upgrade(cfg, "head")


def test_0182_follows_0181_and_bounds_its_lock_wait() -> None:
    module = _module()
    assert module.revision == "0182"
    assert module.down_revision == "0181"
    for fn in (module.upgrade, module.downgrade):
        assert "SET LOCAL lock_timeout" in inspect.getsource(fn)
