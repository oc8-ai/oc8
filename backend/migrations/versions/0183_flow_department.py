"""Department-scoped flow rights: the seat toggle and a version's owning department.

`org_member_department.flow_manage` -- the seat toggle that lets a member
manage the flows (and their triggers) one department owns, the way
`agent_manage` (0048) lets them manage its agents. `NOT NULL DEFAULT false`:
nobody gains a right from this migration. Never a permission string;
`flow:manage` stays tenant-wide and NEVER_DELEGATABLE.

`flow_version.department_id` -- the version's owning department, its spec's
`trigger.from_department_id` denormalised at insert (`oc8.authz.flow_access`).
Immutable like the rest of a version. Nullable: NULL means "no usable owning
department", which only tenant-wide holders may see or manage. The FK sets it
NULL if a department row is ever deleted outright (departments are archived,
not deleted, so this is the safe default rather than a path anything takes).

Backfill: a version gets the department its spec names only when that is a
live (`deleted_at IS NULL`), non-personal department of the version's own
tenant. Anything else -- missing, archived, personal, another tenant's, not a
uuid at all -- stays NULL, i.e. tenant-wide only, the fail-closed direction.

Re-runnable: every step is guarded (IF NOT EXISTS, a constraint looked up
before it is added, a backfill that only fills NULLs), so an upgrade over a
database stamped below 0183 converges. Downgrade drops both columns.

Revision ID: 0183
Revises: 0182
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0183"
down_revision: str | None = "0182"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: What a uuid reduces to once its wrapping and hyphens are stripped.
_HEX = "^[0-9a-f]{32}$"
#: The wrapping around a uuid that pydantic accepts: a `urn:uuid:` prefix
#: (matched lowercased) or braces.
_WRAPPING = "^urn:uuid:|^[{]|[}]$"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE org_member_department "
        "ADD COLUMN IF NOT EXISTS flow_manage boolean NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE flow_version ADD COLUMN IF NOT EXISTS department_id uuid")
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conname = 'fk_flow_version_department_id'
          ) THEN
            ALTER TABLE flow_version
              ADD CONSTRAINT fk_flow_version_department_id
              FOREIGN KEY (department_id) REFERENCES department(id) ON DELETE SET NULL;
          END IF;
        END $$
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_flow_version_department_id ON flow_version (department_id)"
    )
    # Every spelling pydantic's UUID parses (and publish therefore accepted):
    # hyphenated, 32 hex digits, either case, in braces, or as a
    # `urn:uuid:` URN. `src` reduces each to 32 lowercase hex digits; the
    # CASE then casts only what matches, so anything else leaves the version
    # NULL rather than aborting the migration. The cast sits inside a CASE,
    # not behind a sibling AND term, because Postgres does not promise to
    # evaluate AND terms left to right.
    op.execute(f"""
        UPDATE flow_version AS fv
        SET department_id = d.id
        FROM (
            SELECT id, CASE WHEN hex ~ '{_HEX}' THEN hex::uuid END AS named
            FROM (
                SELECT id, replace(
                    regexp_replace(
                        lower(spec -> 'trigger' ->> 'from_department_id'),
                        '{_WRAPPING}', '', 'g'
                    ),
                    '-', ''
                ) AS hex
                FROM flow_version
                WHERE department_id IS NULL
                  AND jsonb_typeof(spec -> 'trigger' -> 'from_department_id') = 'string'
            ) AS raw
        ) AS src
        JOIN department AS d ON d.id = src.named
        WHERE fv.id = src.id
          AND fv.department_id IS NULL
          AND d.tenant_id = fv.tenant_id
          AND d.deleted_at IS NULL
          AND d.kind <> 'personal'
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_flow_version_department_id")
    op.execute("ALTER TABLE flow_version DROP CONSTRAINT IF EXISTS fk_flow_version_department_id")
    op.execute("ALTER TABLE flow_version DROP COLUMN IF EXISTS department_id")
    op.execute("ALTER TABLE org_member_department DROP COLUMN IF EXISTS flow_manage")
