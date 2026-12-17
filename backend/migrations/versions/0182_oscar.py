"""The Copilot is called Oscar.

Every member's `copilot_profile.display_name` becomes "Oscar" and so does
its default: the name is no longer editable (`PATCH /copilot/profile` takes
nothing), and the API answers "Oscar" whatever a row holds. The tenant
Assistant and its department, still called "oc8 Assistant" as they were
born, become "Oscar"; a name an admin gave either is left alone. The agent's
name is not part of a version (`agents.versioning._VERSIONED_COLUMNS`), so
nothing is republished. `oc8.agent.assistant` does the same rename lazily for
a row this revision did not see.

The migration role owns the tables and bypasses row-level security, so the
updates reach every tenant in one statement each, as 0083 and 0158 do.

Downgrade restores the default "Copilot" and the name "oc8 Assistant" of an
Assistant and department still called "Oscar". The names members had chosen
for their Copilot are not kept anywhere and cannot be restored: every
profile goes back to "Copilot".

Revision ID: 0182
Revises: 0181
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0182"
down_revision: str | None = "0181"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rename(old: str, new: str) -> None:
    op.execute(f"UPDATE agent SET name = '{new}' WHERE is_tenant_assistant AND name = '{old}'")
    op.execute(f"UPDATE department SET name = '{new}' WHERE kind = 'assistant' AND name = '{old}'")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE copilot_profile ALTER COLUMN display_name SET DEFAULT 'Oscar'")
    op.execute("UPDATE copilot_profile SET display_name = 'Oscar' WHERE display_name <> 'Oscar'")
    _rename("oc8 Assistant", "Oscar")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE copilot_profile ALTER COLUMN display_name SET DEFAULT 'Copilot'")
    # The names members chose before 0182 are gone: every profile is "Copilot".
    op.execute("UPDATE copilot_profile SET display_name = 'Copilot'")
    _rename("Oscar", "oc8 Assistant")
