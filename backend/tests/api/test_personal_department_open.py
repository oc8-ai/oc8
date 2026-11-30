"""`POST /personal-department`: a member's personal department is opened --
created from the organisation's defaults -- before the first hire, so it is
listed among their departments. Idempotent; a switched-off feature creates
none."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.departments.personal import ENABLED_KEY
from oc8.main import create_app
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_SUBJECT = "ada"


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=_SUBJECT, role="member")
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _tenant(app_session: AppSessionFactory, *, enabled: bool) -> uuid.UUID:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t-{tenant.hex[:8]}",
                name="T",
                settings={ENABLED_KEY: enabled},
            )
        )
        db.add(
            m.OrgMember(
                tenant_id=tenant,
                subject=_SUBJECT,
                subject_uuid=subject_uuid_for(_SUBJECT),
                display_name="Ada Lovelace",
            )
        )
        await db.flush()
    return tenant


async def _personal_ids(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[uuid.UUID]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.Department.id).where(m.Department.kind == DEPARTMENT_KIND_PERSONAL)
                )
            ).scalars()
        )


async def test_opening_creates_the_department_once_and_the_owner_reads_it(
    app_session: AppSessionFactory,
) -> None:
    tenant = await _tenant(app_session, enabled=True)
    async with _http() as c:
        first = await c.post("/api/v1/personal-department", json={}, headers=_headers(tenant))
        again = await c.post("/api/v1/personal-department", json={}, headers=_headers(tenant))
        mine = await c.get("/api/v1/personal-department", headers=_headers(tenant))
        assert first.status_code == 200, first.text
        dept_id = first.json()["department"]["id"]
        detail = await c.get(f"/api/v1/departments/{dept_id}", headers=_headers(tenant))

    assert first.json()["department"]["name"] == "Ada Lovelace"
    assert again.json()["department"]["id"] == dept_id
    assert mine.json()["department"]["id"] == dept_id
    assert await _personal_ids(app_session, tenant) == [uuid.UUID(dept_id)]
    assert detail.status_code == 200, detail.text
    assert detail.json()["contentHidden"] is False


async def test_a_switched_off_feature_opens_none(app_session: AppSessionFactory) -> None:
    tenant = await _tenant(app_session, enabled=False)
    async with _http() as c:
        r = await c.post("/api/v1/personal-department", json={}, headers=_headers(tenant))
    assert r.status_code == 403
    assert r.json()["detail"] == {"error": "personal_departments_disabled"}
    assert await _personal_ids(app_session, tenant) == []
