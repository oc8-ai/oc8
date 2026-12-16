"""What started an ingestion job, and when it ran: the run log of a source.

`ingestion_job.trigger` (`scheduled`, `manual` or `access_sweep`),
`started_at` and `finished_at`. Catalogue-only: nullable columns without a
default, so old rows keep NULL (shown as "unknown") and nothing is rewritten.
The table is a tenant table already; new columns fall under its RLS policy
and grants. The CHECK is added NOT VALID and then validated (a scan, no
rewrite).

Revision ID: 0178
Revises: 0177
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0178"
down_revision: str | None = "0177"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CK = "ck_ingestion_job_trigger"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE ingestion_job "
        "ADD COLUMN IF NOT EXISTS trigger text, "
        "ADD COLUMN IF NOT EXISTS started_at timestamptz, "
        "ADD COLUMN IF NOT EXISTS finished_at timestamptz"
    )
    op.execute(
        f"ALTER TABLE ingestion_job DROP CONSTRAINT IF EXISTS {_CK}, "
        f"ADD CONSTRAINT {_CK} "
        "CHECK (trigger IN ('scheduled','manual','access_sweep')) NOT VALID"
    )
    op.execute(f"ALTER TABLE ingestion_job VALIDATE CONSTRAINT {_CK}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"ALTER TABLE ingestion_job DROP CONSTRAINT IF EXISTS {_CK}, "
        "DROP COLUMN IF EXISTS finished_at, "
        "DROP COLUMN IF EXISTS started_at, "
        "DROP COLUMN IF EXISTS trigger"
    )
