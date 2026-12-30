"""An office where Oscar read something on the administrator's own login, in a system that an
administrator blocks later."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.connections.blocked import set_blocked_systems
from oc8.data_rights.touched import system_key
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office, copilot_run

WORDS = "Meier hat gekündigt"
SYSTEM = "zz_unknown"


@dataclass(frozen=True)
class ClosedWords:
    app_session: AppSessionFactory
    office: BuilderOffice
    #: A turn of the administrator's own chat, and what it holds.
    run_id: uuid.UUID
    task_id: uuid.UUID
    entry: str

    @property
    def tenant(self) -> uuid.UUID:
        return self.office.tenant

    async def block(self, names: Collection[str] = (SYSTEM,)) -> None:
        async with self.app_session(self.tenant) as db:
            await set_blocked_systems(db, tenant_id=self.tenant, tool_keys=list(names))

    async def unblock(self) -> None:
        await self.block(())

    @asynccontextmanager
    async def client(
        self, subject: str = "admin", role: str = "org_admin"
    ) -> AsyncIterator[AsyncClient]:
        token = get_identity_provider().mint(tenant_id=self.tenant, subject=subject, role=role)
        app = create_app()
        async with (
            LifespanManager(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://t/api/v1",
                headers={"Authorization": f"Bearer {token}"},
            ) as http,
        ):
            yield http


async def closed_words(app_session: AppSessionFactory) -> ClosedWords:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        db.add(m.Organization(id=tenant, name="ACME", slug=f"t-{tenant.hex[:12]}"))
        (await db.get_one(m.OrgMember, office.admin.member_id)).last_token_role = "org_admin"
        entry = await _own_entry(db, office)
        run, task = await copilot_run(db, office, seat=office.admin, data_areas=[entry])
        return ClosedWords(app_session, office, run.id, task.id, entry)


async def _own_entry(db: AsyncSession, office: BuilderOffice) -> str:
    conn = m.McpConnection(
        tenant_id=office.tenant,
        name=SYSTEM,
        transport="streamable_http",
        server_url="https://zz.example/mcp",
        config={},
    )
    db.add(conn)
    await db.flush()
    return f"{system_key(conn)}:member:{office.admin.member_id}"
