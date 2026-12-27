"""Appointments and mails of members, put in directly."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import bind_member

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)
OWN = (m.WorldOwnSource, m.WorldOwnEntry, m.WorldOwnPerson)


async def login(
    db: AsyncSession, tenant: uuid.UUID, owner: uuid.UUID, account: str = ""
) -> m.OAuthConnection:
    row = m.OAuthConnection(
        tenant_id=tenant,
        provider="microsoft",
        account_label=account or f"{owner}@acme.test",
        access_secret_ref="",
        client_source="platform",
        owner_member_id=owner,
    )
    db.add(row)
    await db.flush()
    return row


async def source(
    db: AsyncSession, signed_in: m.OAuthConnection | m.Credential, **fields: Any
) -> m.WorldOwnSource:
    assert signed_in.owner_member_id is not None
    is_credential = isinstance(signed_in, m.Credential)
    row = m.WorldOwnSource(
        **{
            "tenant_id": signed_in.tenant_id,
            "member_id": signed_in.owner_member_id,
            "credential_id": signed_in.id if is_credential else None,
            "oauth_connection_id": None if is_credential else signed_in.id,
            "feed": "calendar",
            "account": getattr(signed_in, "account_label", "") or "anna",
            "state": "live",
            **fields,
        }
    )
    await bind_member(db, row.member_id)
    db.add(row)
    await db.flush()
    return row


async def entry(
    db: AsyncSession, of: m.WorldOwnSource, *mails: str, **fields: Any
) -> m.WorldOwnEntry:
    row = m.WorldOwnEntry(
        **{
            "tenant_id": of.tenant_id,
            "member_id": of.member_id,
            "source_id": of.id,
            "kind": "appointment",
            "there": uuid.uuid4().hex,
            "title": "Lunch",
            "starts_at": NOW,
            "ends_at": NOW + dt.timedelta(hours=1),
            **fields,
        }
    )
    await bind_member(db, of.member_id)
    db.add(row)
    await db.flush()
    db.add_all(
        m.WorldOwnPerson(
            tenant_id=of.tenant_id,
            member_id=of.member_id,
            entry_id=row.id,
            mail=mail,
            domain=mail.partition("@")[2],
            name=mail.partition("@")[0],
            role="with",
        )
        for mail in mails
    )
    await db.flush()
    return row
