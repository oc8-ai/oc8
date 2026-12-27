"""Removing a connection everywhere it lives: the provider (best effort), the
secret store, the in-process token cache, and the row. Shared by the
Connections API, the legacy disconnect route and member removal.

add/flush only, never commit -- the caller owns the transaction.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.credentials.service import delete_unshared_secrets, owns_ref
from oc8.events.sources import LoginTarget, disable_triggers_on_login
from oc8.oauth.errors import OAuthError
from oc8.oauth.http import get_client
from oc8.oauth.providers import get_provider
from oc8.oauth.tokens import delete_tokens, invalidate_delegated_tokens
from oc8.secrets.service import resolve_secret

logger = logging.getLogger(__name__)


def close_sessions_after_commit(
    db: AsyncSession, *, login_id: uuid.UUID | None = None, member_id: uuid.UUID | None = None
) -> None:
    """Once `db`'s transaction commits, close the pooled bridge sessions
    started with the login `login_id` (whoever they act for, an organisation
    login's too) and those acting for `member_id`: a deleted or revoked
    login's secret must not linger in an idle bridge until the pool's idle
    timeout. After the commit only: a rolled-back delete closes nothing.
    Per process, like the pool; another process's idle sessions still go at
    their idle timeout, and every call is refused anyway once the login is
    gone."""
    if login_id is None and member_id is None:
        return
    from oc8.agent import mcp_pool
    from oc8.realtime.emit import publish_after_commit

    async def _close() -> None:
        if login_id is not None:
            await mcp_pool.close_login(login_id)
        if member_id is not None:
            await mcp_pool.close_identity(member_id)

    publish_after_commit(db, _close)


async def revoke_oauth_connection(db: AsyncSession, conn: m.OAuthConnection) -> None:
    # Only an authorization-code row holds a user's refresh token; for
    # client_credentials/service_account rows `refresh_secret_ref` holds the
    # app's own secret or key, which must never be posted anywhere.
    try:
        revoke_url = get_provider(conn.provider).revoke_url
    except OAuthError:
        revoke_url = None
    if revoke_url and conn.refresh_secret_ref and conn.grant_type == "authorization_code":
        try:
            token = await resolve_secret(db, tenant_id=conn.tenant_id, ref=conn.refresh_secret_ref)
            async with get_client() as http_client:
                await http_client.post(revoke_url, data={"token": token})
        except Exception as exc:  # best effort: a dead provider must not pin secrets forever
            logger.warning("provider revoke failed for %s: %s", conn.id, exc)
    # A trigger polling this login stops; its target goes with the row (ON
    # DELETE SET NULL) and nothing would poll it again. Before the row is locked,
    # as a trigger that gets another target locks them.
    await disable_triggers_on_login(db, conn.tenant_id, LoginTarget("oauth", conn.id))
    # Then the row, and only then its tokens: a renewal locks them in this order.
    await db.flush()
    await db.execute(
        select(m.OAuthConnection.id).where(m.OAuthConnection.id == conn.id).with_for_update()
    )
    await delete_tokens(db, tenant_id=conn.tenant_id, connection_id=conn.id)
    # The stored tokens are only half of what this connection can still serve:
    # delegated (domain-wide-delegation) tokens live in a process-local cache
    # keyed by connection, not in the secret store, and would otherwise stay
    # servable for up to an hour after the row was removed.
    invalidate_delegated_tokens(conn.id)
    from oc8.world.sources import login_removed

    await login_removed(db, conn)
    close_sessions_after_commit(db, login_id=conn.id, member_id=conn.owner_member_id)
    await db.delete(conn)
    await db.flush()


async def delete_credential_with_secrets(db: AsyncSession, cred: m.Credential) -> None:
    """Delete the row and the secrets no other credential still refers to."""
    from oc8.world.sources import login_removed

    await login_removed(db, cred)
    refs = [ref for ref in dict(cred.secret_refs or {}).values() if owns_ref(cred.id, ref)]
    close_sessions_after_commit(db, login_id=cred.id, member_id=cred.owner_member_id)
    await db.delete(cred)
    await db.flush()
    await delete_unshared_secrets(db, tenant_id=cred.tenant_id, refs=refs)


async def purge_member_connections(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> int:
    """Everything a removed member connected for themselves. Soft-deleting the
    member never fires the FK cascade, so this is what removes it."""
    conns = (
        (
            await db.execute(
                select(m.OAuthConnection).where(
                    m.OAuthConnection.tenant_id == tenant_id,
                    m.OAuthConnection.owner_member_id == member_id,
                )
            )
        )
        .scalars()
        .all()
    )
    for conn in conns:
        await revoke_oauth_connection(db, conn)
    creds = (
        (
            await db.execute(
                select(m.Credential).where(
                    m.Credential.tenant_id == tenant_id, m.Credential.owner_member_id == member_id
                )
            )
        )
        .scalars()
        .all()
    )
    for cred in creds:
        await delete_credential_with_secrets(db, cred)
    # Sessions of theirs on a shared login too: they act for nobody now.
    close_sessions_after_commit(db, member_id=member_id)
    return len(conns) + len(creds)
