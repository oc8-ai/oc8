"""data_source gains `org_wide_without_sign_in`: whether a source that follows
source access shows its organisation-wide documents to everyone in oc8 and to
runs without a person, or only to people whose own login at the source
confirms them as members of the organisation.

Off by default: oc8 cannot tell a guest from a member without the person's own
login, so organisation-wide documents reach only confirmed members until an
admin turns it on.

Downgrading drops the column.

Revision ID: 0156
Revises: 0155
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0156"
down_revision: str | None = "0155"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE data_source ADD COLUMN IF NOT EXISTS "
        "org_wide_without_sign_in boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE data_source DROP COLUMN IF EXISTS org_wide_without_sign_in")
