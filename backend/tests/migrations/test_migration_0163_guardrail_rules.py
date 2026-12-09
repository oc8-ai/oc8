"""Migration 0163: `agent.guardrails` defaults to `{}` and the rule status
table keeps one row per rule version with a known check. Downgrading drops
both. Runs inside a transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0163_guardrail_rules.py"

_TENANT = uuid.uuid4()


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0163", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status(conn: sa.Connection, agent_id: uuid.UUID, rule_hash: str, check: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO agent_guardrail_rule_status "
            '(id, tenant_id, agent_id, rule_id, rule_hash, "check") '
            "VALUES (:i, :t, :a, 'r1', :h, :c)"
        ),
        {"i": uuid.uuid4(), "t": _TENANT, "a": agent_id, "h": rule_hash, "c": check},
    )


def _exists(conn: sa.Connection, sql: str) -> bool:
    return bool(conn.execute(sa.text(sql)).scalar())


_HAS_COLUMN = (
    "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() "
    "AND table_name = 'agent' AND column_name = 'guardrails'"
)
_HAS_TABLE = "SELECT to_regclass('agent_guardrail_rule_status') IS NOT NULL"


def test_upgrade_adds_column_and_status_table_and_downgrade_drops_them(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    agent_id = uuid.uuid4()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            column_after_downgrade = _exists(conn, _HAS_COLUMN)
            table_after_downgrade = _exists(conn, _HAS_TABLE)

            conn.execute(
                sa.text(
                    "INSERT INTO agent (id, tenant_id, department_id, name, role_title, mission, "
                    "definition, narrowing, narrowing_overridden_keys, is_team_lead, "
                    "is_tenant_assistant, status, trust_level, presentation) "
                    "VALUES (:i, :t, :d, 'Pre', '', '', '{}', '{}', '[]', false, false, "
                    "'stopped', 'first_party', '{}')"
                ),
                {"i": agent_id, "t": _TENANT, "d": uuid.uuid4()},
            )

            module.upgrade()
            module.upgrade()  # idempotent
            existing = conn.execute(
                sa.text("SELECT guardrails FROM agent WHERE id = :i"), {"i": agent_id}
            ).scalar()
            _status(conn, agent_id, "h1", "pending")
            _status(conn, agent_id, "h2", "checkable")
            detail = conn.execute(
                sa.text("SELECT detail FROM agent_guardrail_rule_status WHERE rule_hash = 'h1'")
            ).scalar()
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _status(conn, agent_id, "h1", "uncheckable")
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _status(conn, agent_id, "h3", "maybe")
            rls = _exists(
                conn,
                "SELECT relrowsecurity FROM pg_class WHERE relname = 'agent_guardrail_rule_status'",
            )

            module.downgrade()
            column_after_second_downgrade = _exists(conn, _HAS_COLUMN)
            table_after_second_downgrade = _exists(conn, _HAS_TABLE)
        conn.rollback()
    engine.dispose()
    assert column_after_downgrade is False
    assert table_after_downgrade is False
    assert existing == {}
    assert detail == {}
    assert rls is True
    assert column_after_second_downgrade is False
    assert table_after_second_downgrade is False
