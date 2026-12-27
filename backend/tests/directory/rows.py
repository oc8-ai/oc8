"""An organisation with a directory: its members and entries."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from oc8 import models as m
from oc8.directory.hiding import entry_key, hide
from oc8.directory.read import DIRECTORY_SETTING, Colleague, people
from tests.conftest import AppSessionFactory

Shown = tuple[str, str | None, str | None]


@dataclass(frozen=True)
class Firm:
    app_session: AppSessionFactory
    tenant: uuid.UUID

    async def member(self, name: str = "", mail: str | None = None, **fields: Any) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            subject = fields.pop("subject", uuid.uuid4().hex)
            row = m.OrgMember(
                tenant_id=self.tenant,
                subject=subject,
                subject_uuid=uuid.uuid4(),
                display_name=name,
                email=mail,
                **fields,
            )
            db.add(row)
            await db.flush()
            return row.id

    async def entry(
        self, name: str, source: str = "hand", *, hidden: bool = False, **fields: Any
    ) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            row = m.DirectoryPerson(
                tenant_id=self.tenant,
                source=source,
                there=fields.pop("there", uuid.uuid4().hex),
                name=name,
                **fields,
            )
            db.add(row)
            await db.flush()
            if hidden:
                await hide(db, self.tenant, entry_key(source, row.there))
            return row.id

    async def fetched(self, name: str, **fields: Any) -> uuid.UUID:
        return await self.entry(name, "microsoft", **fields)

    async def people(self, text: str | None = None) -> list[Colleague]:
        async with self.app_session(self.tenant) as db:
            return (await people(db, text=text, after=None, limit=200)).items

    async def shown(self, text: str | None = None) -> list[Shown]:
        return [(one.name, one.department, one.job_title) for one in await self.people(text)]


async def firm(app_session: AppSessionFactory, *, on: bool = True) -> Firm:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        settings = {DIRECTORY_SETTING: True} if on else {}
        db.add(m.Organization(id=tenant, slug=tenant.hex, name="Acme", settings=settings))
    return Firm(app_session, tenant)
