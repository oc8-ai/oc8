"""Which run wrote the words of a responsibility and of its follow-ups.

- `responsibility.next_step_run_id`: whose turn wrote the next step. Its title and goal are
  of `created_by_run_id`, which is there.
- `trigger.written_by_run_id`: whose turn wrote the text of a follow-up.

What quotes them is as sensitive as what that run had read (`oc8.data_rights.pins`), and
any chat of the member may write them. NULL where nobody can tell: what is there already
stays so, and counts as confidential at least and as holding what the member's runs with
Oscar read until it was last changed. No foreign key, like `created_by_run_id`: a run that
is gone counts alike.

Both columns are nullable and without a default, so neither table is rewritten. A process
of the version before goes on writing NULL. It also leaves a writer standing whose next
step it replaces, so none of them may run beside this one (DEPLOY.md).

Revision ID: 0202
Revises: 0201
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0202"
down_revision: str | None = "0201"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE responsibility ADD COLUMN IF NOT EXISTS next_step_run_id uuid")
    op.execute('ALTER TABLE "trigger" ADD COLUMN IF NOT EXISTS written_by_run_id uuid')


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute('ALTER TABLE "trigger" DROP COLUMN IF EXISTS written_by_run_id')
    op.execute("ALTER TABLE responsibility DROP COLUMN IF EXISTS next_step_run_id")
