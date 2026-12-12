"""`departments_of_members` is `member_departments` for many members in one
read: the same departments per member, as ids."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from oc8 import models as m
from oc8.authz.scope import subject_uuid_for
from oc8.departments.repo import departments_of_members, member_departments
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_the_batch_answers_as_member_departments(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        support = m.Department(tenant_id=tenant, name="Support", frame={})
        sales = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        gone = m.Department(
            tenant_id=tenant, name="Alt", frame={}, deleted_at=dt.datetime.now(dt.UTC)
        )
        db.add_all([support, sales, gone])
        await db.flush()

        def member(subject: str, **kw: object) -> m.OrgMember:
            return m.OrgMember(
                tenant_id=tenant, subject=subject, subject_uuid=subject_uuid_for(subject), **kw
            )

        seated, revoked, everywhere, nowhere, owner = (
            member("seated"),
            member("revoked"),
            member("everywhere", all_departments=True),
            member("nowhere"),
            member("owner"),
        )
        db.add_all([seated, revoked, everywhere, nowhere, owner])
        await db.flush()
        personal = m.Department(
            tenant_id=tenant,
            name="Meine",
            kind="personal",
            owner_member_id=owner.id,
            frame={"closed": "true"},
        )
        db.add(personal)
        await db.flush()
        for who, dept, revoked_at in (
            (seated, support, None),
            (seated, gone, None),
            (revoked, sales, dt.datetime.now(dt.UTC)),
            (owner, personal, None),
        ):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=who.id,
                    department_id=dept.id,
                    seat_role="dept_viewer",
                    revoked_at=revoked_at,
                )
            )
        await db.flush()
        members = [seated, revoked, everywhere, nowhere, owner]
        batch = await departments_of_members(
            db, tenant_id=tenant, member_ids=[x.id for x in members] + [uuid.uuid4()]
        )
        for x in members:
            one = frozenset(d.id for d in await member_departments(db, member=x))
            assert batch.get(x.id, frozenset()) == one, x.subject
        assert batch[seated.id] == {support.id}
        assert batch[everywhere.id] == {support.id, sales.id}
        assert set(batch) == {seated.id, everywhere.id}
        assert await departments_of_members(db, tenant_id=tenant, member_ids=[]) == {}
