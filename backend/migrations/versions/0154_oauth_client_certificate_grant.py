"""oauth_connection gains 'client_certificate' as a grant_type value: an app
that signs in with a certificate (an RS256 client assertion) instead of a
client secret. Some resource APIs accept only certificate-issued app-only
tokens. The private key lives in the secret store under the row's
refresh_secret_ref; the public certificate in provider_metadata.

Downgrading turns every certificate row back into a client_credentials row
marked needs_reauth: its stored credential is a private key, not a secret, so
it cannot mint until an admin submits a client secret again.

Revision ID: 0154
Revises: 0153
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0154"
down_revision: str | None = "0153"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE oauth_connection DROP CONSTRAINT ck_oauth_conn_grant_type")
    op.execute(
        "ALTER TABLE oauth_connection ADD CONSTRAINT ck_oauth_conn_grant_type "
        "CHECK (grant_type IN ('authorization_code','client_credentials',"
        "'client_certificate','service_account','device_code'))"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "UPDATE oauth_connection SET grant_type = 'client_credentials', "
        "status = 'needs_reauth' WHERE grant_type = 'client_certificate'"
    )
    op.execute("ALTER TABLE oauth_connection DROP CONSTRAINT ck_oauth_conn_grant_type")
    op.execute(
        "ALTER TABLE oauth_connection ADD CONSTRAINT ck_oauth_conn_grant_type "
        "CHECK (grant_type IN "
        "('authorization_code','client_credentials','service_account','device_code'))"
    )
