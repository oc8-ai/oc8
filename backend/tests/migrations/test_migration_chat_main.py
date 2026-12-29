"""The migration of the main conversation: at most one for each member, only a kept chat, and
no grant that loses its end when the version before comes back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8 import models as m

_VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"


def _module() -> Any:
    # By its name, not its number: the number is given at merge.
    (path,) = _VERSIONS.glob("*_chat_main.py")
    spec = importlib.util.spec_from_file_location("oc8_migration_chat_main", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _chat(conn: sa.Connection, ids: dict[str, uuid.UUID], **extra: Any) -> uuid.UUID:
    row = {"id": uuid.uuid4(), "tenant_id": ids["t"], "member_id": ids["m"], "agent_id": ids["a"]}
    row.update(extra)
    names = ", ".join(row)
    values = ", ".join(f":{name}" for name in row)
    conn.execute(sa.text(f"INSERT INTO chat_session ({names}) VALUES ({values})"), row)
    return uuid.UUID(str(row["id"]))


def _grant(conn: sa.Connection, ids: dict[str, uuid.UUID], tool: str, end: str) -> None:
    card = uuid.uuid4()
    conn.execute(
        sa.insert(m.ApprovalRequest).values(
            id=card,
            tenant_id=ids["t"],
            agent_id=ids["a"],
            action_type="direct_access",
            title="",
            payload={},
        )
    )
    conn.execute(
        sa.text(
            "INSERT INTO direct_access_grant (id, tenant_id, chat_session_id, member_id, "
            f"tool_key, approval_id, expires_at) VALUES (:id, :t, :s, :m, :tool, :ap, {end})"
        ),
        {**ids, "id": uuid.uuid4(), "ap": card, "tool": tool},
    )


def _ids() -> dict[str, uuid.UUID]:
    return {key: uuid.uuid4() for key in ("t", "m", "a")}


def test_one_main_conversation_for_each_member_and_only_a_kept_chat(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    with engine.connect() as conn:
        ids = _ids()
        _chat(conn, ids)
        _chat(conn, ids)
        _chat(conn, ids, main=True)
        _chat(conn, {**ids, "m": uuid.uuid4()}, main=True)
        with pytest.raises(sa.exc.IntegrityError, match="uq_chat_session_main"):
            with conn.begin_nested():
                _chat(conn, ids, main=True)
        for wrong in ({"temporary": True}, {"kind": "live"}):
            with pytest.raises(sa.exc.IntegrityError, match="ck_chat_session_main"):
                with conn.begin_nested():
                    _chat(conn, _ids(), main=True, **wrong)
        conn.rollback()
    engine.dispose()


def test_a_downgrade_leaves_no_grant_without_its_end(pg_url: str) -> None:
    """The version before knows no end: what has one is revoked, the others stay."""
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        ids = _ids()
        ids["s"] = _chat(conn, ids, main=True)
        _grant(conn, ids, "open", "NULL")
        _grant(conn, ids, "running", "now() + interval '3 hours'")
        _grant(conn, ids, "over", "now() - interval '3 hours'")
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            live = conn.execute(
                sa.text(
                    "SELECT tool_key FROM direct_access_grant "
                    "WHERE chat_session_id = :s AND revoked_at IS NULL"
                ),
                ids,
            )
            assert live.scalars().all() == ["open"]
            # The conversation itself stays, as an ordinary chat.
            kept = conn.execute(sa.text("SELECT count(*) FROM chat_session WHERE id = :s"), ids)
            assert kept.scalar() == 1
            module.upgrade()
            module.upgrade()  # may run twice
        marked = conn.execute(sa.text("SELECT main FROM chat_session WHERE id = :s"), ids)
        assert marked.scalar() is False
        conn.rollback()
    engine.dispose()
