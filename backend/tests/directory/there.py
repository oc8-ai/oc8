"""A company's directory that is not there, and an organisation that may read it."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from oc8 import models as m
from oc8.directory import source, sync
from oc8.directory.contract import DirectoryLogin, Person
from tests.connections.helpers import enable_plugin_row
from tests.directory.rows import Firm

CAPA = "microsoft365"
TID = "11111111-1111-4111-8111-111111111111"
NOW = dt.datetime(2026, 12, 27, 9, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)


def person(oid: str, name: str, **fields: Any) -> Person:
    return Person(f"{fields.pop('tid', TID)}:{oid}", name, **fields)


@dataclass
class There:
    people_: list[Person] = field(default_factory=list)
    #: Called before each one is said, with how many were.
    before: Callable[[int], Awaitable[None]] | None = None
    readings: int = 0
    logins: list[DirectoryLogin] = field(default_factory=list)
    no_token: Exception | None = None

    async def people(self, login: DirectoryLogin) -> AsyncIterator[Person]:
        self.readings += 1
        self.logins.append(login)
        for n, one in enumerate([*self.people_, None]):
            if self.before is not None:
                await self.before(n)
            if one is not None:
                yield one

    def fail(self, exc: Exception, at: int = 0) -> None:
        async def before(n: int) -> None:
            if n == at:
                raise exc

        self.before = before


@dataclass(frozen=True)
class Fetching:
    acme: Firm
    there: There
    login: uuid.UUID

    async def read(self, now: dt.datetime = NOW) -> str | None:
        return await sync.read_directory(self.acme.tenant, now=now)

    async def status(self, now: dt.datetime = NOW) -> source.Status:
        async with self.acme.app_session(self.acme.tenant) as db:
            found = await source.status(db, self.acme.tenant, now=now)
        assert found is not None
        return found

    async def row(self) -> m.DirectorySource | None:
        async with self.acme.app_session(self.acme.tenant) as db:
            found: m.DirectorySource | None = await db.scalar(select(m.DirectorySource))
            return found

    async def names(self) -> list[str]:
        return [name for name, _, _ in await self.acme.shown()]


async def app_login(acme: Firm, account: str = "app", tid: str = TID, **fields: Any) -> uuid.UUID:
    """The app registration of the organisation."""
    async with acme.app_session(acme.tenant) as db:
        row = m.OAuthConnection(
            **{
                "tenant_id": acme.tenant,
                "provider": "microsoft",
                "account_label": account,
                "access_secret_ref": "",
                "client_source": "tenant",
                "grant_type": "client_certificate",
                "azure_tenant_id": tid,
                **fields,
            }
        )
        db.add(row)
        await db.flush()
        return row.id


async def signed_in(acme: Firm, member: uuid.UUID, subject: str, **fields: Any) -> uuid.UUID:
    """A member's own Microsoft login."""
    return await app_login(
        acme,
        account=f"{uuid.uuid4()}@acme.test",
        grant_type="authorization_code",
        owner_member_id=member,
        provider_metadata={"subject": subject},
        **fields,
    )


async def fetching_firm(acme: Firm, there: There) -> Fetching:
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    return Fetching(acme, there, await app_login(acme))
