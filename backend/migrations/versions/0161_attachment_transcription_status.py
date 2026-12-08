"""An audio chat file is transcribed in the background.

`file_attachment.index_status` gains `'transcribing'` (the job has not
finished) and `'done'` (the transcript is the file's `extracted_text`); a
refused transcription is `'failed'`, with a status note as `extracted_text`
(`oc8.storage.attachments.status_note`). No new column.

Downgrading hands a transcribed file over as inline text, and drops a
status note or a pending transcription to no text at all, so the older code
never reads a note as the file's words.

Revision ID: 0161
Revises: 0160
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0161"
down_revision: str | None = "0160"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _check(values: str) -> None:
    op.execute(
        "ALTER TABLE file_attachment DROP CONSTRAINT IF EXISTS ck_file_attachment_index_status"
    )
    op.execute(
        "ALTER TABLE file_attachment ADD CONSTRAINT ck_file_attachment_index_status "
        f"CHECK (index_status IS NULL OR index_status IN ({values}))"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _check("'queued','indexed','failed','inline','transcribing','done'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "UPDATE file_attachment SET extracted_text = NULL "
        "WHERE content_type LIKE 'audio/%' AND index_status IN ('failed','transcribing')"
    )
    op.execute(
        "UPDATE file_attachment SET index_status = 'failed' WHERE index_status = 'transcribing'"
    )
    op.execute("UPDATE file_attachment SET index_status = 'inline' WHERE index_status = 'done'")
    _check("'queued','indexed','failed','inline'")
