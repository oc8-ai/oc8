"""0161: an audio chat file's `index_status` may be `transcribing` or `done`;
downgrading never leaves a status note readable as the file's words."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _insert(conn: psycopg.Connection, status: str, text: str | None, ctype: str) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO file_attachment (id, tenant_id, owner_type, owner_id, bucket_key, "
        "filename, content_type, size_bytes, is_image, index_status, extracted_text, "
        "created_at, updated_at) VALUES (%s, %s, 'chat_message', %s, %s, 'f', %s, 1, false, "
        "%s, %s, now(), now())",
        (row_id, uuid.uuid4(), uuid.uuid4(), uuid.uuid4().hex, ctype, status, text),
    )
    return row_id


def test_transcription_statuses_round_trip(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    with psycopg.connect(dsn, autocommit=True) as conn:
        done = _insert(conn, "done", "the words", "audio/mpeg")
        pending = _insert(conn, "transcribing", None, "audio/mpeg")
        refused = _insert(conn, "failed", "[oc8-status:quota] used up", "audio/mpeg")
        document = _insert(conn, "failed", "a document's text", "text/plain")
        with pytest.raises(psycopg.errors.CheckViolation):
            _insert(conn, "bogus", None, "audio/mpeg")
    command.downgrade(cfg, "0160")
    try:
        with psycopg.connect(dsn) as conn:
            rows = {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    "SELECT id, index_status, extracted_text FROM file_attachment "
                    "WHERE id = ANY(%s)",
                    ([done, pending, refused, document],),
                ).fetchall()
            }
        assert rows[done] == ("inline", "the words")
        assert rows[pending] == ("failed", None)
        assert rows[refused] == ("failed", None)
        assert rows[document] == ("failed", "a document's text")
    finally:
        command.upgrade(cfg, "head")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "DELETE FROM file_attachment WHERE id = ANY(%s)",
                ([done, pending, refused, document],),
            )
