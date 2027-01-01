"""What a member may do with nobody signed in, and when they were last seen.

A stored role, a seat and `all_departments` count for everything. A role known only from
sign-in lets its member chat and read, and only for 30 days after they were last here.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.auth.principal import Principal
from oc8.authz.off_request import SIGN_IN_ROLE_MAX_AGE, OffRequestRights, off_request_rights
from oc8.authz.permissions import (
    AUDITOR,
    COPILOT_USE,
    DEPT_MANAGER,
    MEMBER_ROLE,
    ORG_ADMIN,
    SEAT_APPROVER,
)
from oc8.authz.scope import scope_for_principal, subject_uuid_for
from oc8.db.engine import get_engine
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _ago(**kw: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(**kw)


async def _role(
    db: Any, tenant: uuid.UUID, name: str, *permissions: str, builtin: bool = False, **kw: Any
) -> uuid.UUID:
    role = m.Role(tenant_id=tenant, name=name, builtin=builtin, kind="human", **kw)
    db.add(role)
    await db.flush()
    db.add_all(
        m.RolePermission(tenant_id=tenant, role_id=role.id, permission=p) for p in permissions
    )
    await db.flush()
    return role.id


async def _member(db: Any, tenant: uuid.UUID, **kw: Any) -> m.OrgMember:
    member = m.OrgMember(
        tenant_id=tenant, subject="pat", subject_uuid=subject_uuid_for("pat"), **kw
    )
    db.add(member)
    await db.flush()
    return member


async def _rights(app_session: AppSessionFactory, **kw: Any) -> OffRequestRights:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        return await off_request_rights(db, await _member(db, tenant, **kw))


# ------------------------------------------------------------- a role from sign-in


async def test_a_sign_in_role_chats_until_day_30_and_not_after(
    app_session: AppSessionFactory,
) -> None:
    assert dt.timedelta(days=30) == SIGN_IN_ROLE_MAX_AGE
    until = await _rights(
        app_session, last_token_role=MEMBER_ROLE, last_seen_at=_ago(days=30, minutes=-1)
    )
    assert (until.may_chat, until.read_role) == (True, MEMBER_ROLE)
    after = await _rights(
        app_session, last_token_role=MEMBER_ROLE, last_seen_at=_ago(days=30, minutes=1)
    )
    assert (after.may_chat, after.read_role) == (False, None)


async def test_never_seen_is_not_recent(app_session: AppSessionFactory) -> None:
    """`last_token_role_at` is when the role changed, not when its holder was here."""
    rights = await _rights(
        app_session, last_token_role=MEMBER_ROLE, last_token_role_at=dt.datetime.now(dt.UTC)
    )
    assert (rights.may_chat, rights.read_role) == (False, None)


async def test_a_sign_in_role_without_oscar_does_not_chat(app_session: AppSessionFactory) -> None:
    rights = await _rights(app_session, last_token_role="guest", last_seen_at=_ago())
    assert rights.may_chat is False


async def test_a_sign_in_admin_stands_nowhere(app_session: AppSessionFactory) -> None:
    rights = await _rights(app_session, last_token_role=ORG_ADMIN, last_seen_at=_ago())
    assert rights.read_role == ORG_ADMIN
    assert rights.scope.is_empty
    assert not rights.scope.may_decide(None)


# ------------------------------------------------------------------ a stored role


async def test_an_assigned_role_counts_whenever_its_holder_was_here(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        role_id = await _role(db, tenant, "Praktikant", COPILOT_USE)
        member = await _member(db, tenant, role_id=role_id, last_token_role=ORG_ADMIN)
        rights = await off_request_rights(db, member)
    assert rights.may_chat is True
    assert rights.read_role is None, "an assigned role replaces the one from sign-in"
    assert rights.scope.is_empty


@pytest.mark.parametrize("gone", [False, True])
async def test_an_assigned_role_is_never_made_up_for_by_sign_in(
    app_session: AppSessionFactory, gone: bool
) -> None:
    """Neither one without Oscar nor one that was deleted."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        given = [COPILOT_USE] if gone else []
        role_id = await _role(
            db, tenant, "Leser", *given, deleted_at=dt.datetime.now(dt.UTC) if gone else None
        )
        member = await _member(
            db, tenant, role_id=role_id, last_token_role=ORG_ADMIN, last_seen_at=_ago()
        )
        rights = await off_request_rights(db, member)
    assert (rights.may_chat, rights.read_role) == (False, None)


async def test_where_somebody_stands_comes_from_what_is_stored(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = m.Department(tenant_id=tenant, name="Vertrieb")
        other = m.Department(tenant_id=tenant, name="Entwicklung")
        db.add_all([sales, other])
        await db.flush()
        member = await _member(db, tenant)
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=sales.id,
                seat_role=SEAT_APPROVER,
            )
        )
        await db.flush()
        seated = (await off_request_rights(db, member)).scope
        assert seated.may_decide(sales.id) and not seated.may_view(other.id)

        member.role_id = await _role(db, tenant, AUDITOR, builtin=True)
        auditor = (await off_request_rights(db, member)).scope
        assert auditor.may_view(other.id) and not auditor.may_decide(other.id)

        member.role_id = None
        member.all_departments = True
        assert (await off_request_rights(db, member)).scope.decides_everywhere


async def test_a_removed_member_may_nothing(app_session: AppSessionFactory) -> None:
    rights = await _rights(
        app_session,
        all_departments=True,
        last_token_role=ORG_ADMIN,
        last_seen_at=_ago(),
        deleted_at=_ago(),
    )
    assert (rights.may_chat, rights.read_role) == (False, None)
    assert rights.scope.is_empty


# -------------------------------------------------------------------- last seen


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _headers(tenant: uuid.UUID, role: str = MEMBER_ROLE) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="pat", role=role)
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _statements() -> Iterator[list[str]]:
    seen: list[str] = []
    engine = get_engine().sync_engine

    def note(_conn: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


async def _pat(app_session: AppSessionFactory, tenant: uuid.UUID) -> m.OrgMember:
    async with app_session(tenant) as db:
        return (
            await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "pat"))
        ).scalar_one()


def _writes(statements: list[str]) -> list[str]:
    return [s for s in statements if not s.lstrip().upper().startswith("SELECT")]


async def test_the_second_request_of_a_day_writes_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with _http() as http:
        with _statements() as first:
            assert (await http.get("/api/v1/me", headers=_headers(tenant))).status_code == 200
        with _statements() as second:
            await http.get("/api/v1/me", headers=_headers(tenant))
        with _statements() as third:
            await http.get("/api/v1/me", headers=_headers(tenant))
    assert [s for s in _writes(first) if "last_seen_at=" in s.replace(" ", "")], first
    assert (await _pat(app_session, tenant)).last_seen_at is not None
    assert _writes(second) == []
    assert len(second) == len(third) < len(first)


async def test_a_visit_a_day_later_is_noted(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=MEMBER_ROLE, last_seen_at=_ago(hours=25))
    async with _http() as http:
        await http.get("/api/v1/me", headers=_headers(tenant))
    seen = (await _pat(app_session, tenant)).last_seen_at
    assert seen is not None and seen > _ago(minutes=5)


async def test_a_visit_brings_the_role_it_was_made_with(app_session: AppSessionFactory) -> None:
    """Never a fresh date beside a role that was taken away, on the same day either."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=ORG_ADMIN, last_seen_at=_ago(hours=1))
    async with _http() as http:
        await http.get("/api/v1/me", headers=_headers(tenant, role=""))
    pat = await _pat(app_session, tenant)
    assert pat.last_token_role is None
    async with app_session(tenant) as db:
        assert (await off_request_rights(db, pat)).may_chat is False


@pytest.mark.parametrize("role", ["", MEMBER_ROLE])
async def test_a_refused_visit_brings_its_role_too(
    app_session: AppSessionFactory, role: str
) -> None:
    """The request undoes what it wrote, but she was here, and without the role."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=ORG_ADMIN, last_seen_at=_ago(hours=1))
    path = "/api/v1/approvals" if not role else f"/api/v1/approvals/{uuid.uuid4()}/decision"
    async with _http() as http:
        headers = _headers(tenant, role)
        if role:
            got = await http.post(path, json={"decision": "approve"}, headers=headers)
        else:
            got = await http.get(path, headers=headers)
    assert got.status_code in (403, 404), got.text
    assert (await _pat(app_session, tenant)).last_token_role == (role or None)


async def test_a_refused_visit_brings_its_role_when_its_caller_is_told_twice(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(
            db,
            tenant,
            last_token_role=ORG_ADMIN,
            last_token_role_at=_ago(days=9),
            last_seen_at=_ago(hours=1),
        )
        department = m.Department(tenant_id=tenant, name="Entwicklung", frame={})
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Ada")
        db.add(agent)
        await db.flush()
        path = f"/api/v1/agents/{agent.id}/triggers"
    async with _http() as http:
        got = await http.post(
            path,
            json={"kind": "cron", "cronExpression": "nonsense", "taskText": "x"},
            headers=_headers(tenant, role=DEPT_MANAGER),
        )
    assert got.status_code == 422, got.text
    assert (await _pat(app_session, tenant)).last_token_role == DEPT_MANAGER


async def test_what_was_stored_before_a_visit_is_told_per_member_and_transaction(
    app_session: AppSessionFactory,
) -> None:
    from oc8.authz import last_seen

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=ORG_ADMIN, last_seen_at=_ago(hours=1))
        db.add(
            m.OrgMember(
                tenant_id=tenant,
                subject="ben",
                subject_uuid=subject_uuid_for("ben"),
                last_token_role=MEMBER_ROLE,
                last_seen_at=_ago(hours=1),
            )
        )

    async def due(db: Any, subject: str) -> bool:
        name = Principal(subject=subject, tenant_id=tenant, role=MEMBER_ROLE)
        await scope_for_principal(db, name, upsert=True)
        return last_seen._due(db.info) is not None

    async with app_session(tenant) as db:
        last_seen.expect_visit(db)
        assert await due(db, "pat")
        assert not await due(db, "ben")
        assert await due(db, "pat")
        await db.commit()
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant)}
        )
        assert not await due(db, "pat")


async def test_an_older_request_does_not_bring_a_role_back(app_session: AppSessionFactory) -> None:
    """It began with the role, and ends after a visit without it."""
    from oc8.authz.last_seen import expect_visit, store_visit

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=ORG_ADMIN, last_seen_at=_ago(hours=25))
    async with app_session(tenant) as db:
        expect_visit(db)
        name = Principal(subject="pat", tenant_id=tenant, role=ORG_ADMIN)
        await scope_for_principal(db, name, upsert=True)
        async with _http() as http:
            await http.get("/api/v1/me", headers=_headers(tenant, role=MEMBER_ROLE))
    await store_visit(db, tenant)
    assert (await _pat(app_session, tenant)).last_token_role == MEMBER_ROLE


@pytest.mark.parametrize("path", ["/api/v1/me", "/api/v1/approvals"], ids=["answered", "refused"])
async def test_a_visit_that_cannot_be_stored_changes_no_answer(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from oc8.authz import last_seen

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=ORG_ADMIN, last_seen_at=_ago(hours=25))
    async with _http() as http:
        expected = await http.get(path, headers=_headers(tenant, role=""))
    async with app_session(tenant) as db:
        pat = (await db.execute(select(m.OrgMember))).scalar_one()
        pat.last_token_role, pat.last_seen_at = ORG_ADMIN, _ago(hours=25)
    monkeypatch.setattr(last_seen, "_visited", lambda *_a: text("SELECT 1 / 0"))
    async with _http() as http:
        got = await http.get(path, headers=_headers(tenant, role=""))
    assert (got.status_code, got.json()) == (expected.status_code, expected.json())


async def test_work_without_a_sign_in_is_no_visit(app_session: AppSessionFactory) -> None:
    """A run, or an external client with a key, that acts under a member's name must not
    keep their role from sign-in alive."""
    tenant = uuid.uuid4()
    long_ago = _ago(days=40)
    async with app_session(tenant) as db:
        await _member(db, tenant, last_token_role=MEMBER_ROLE, last_seen_at=long_ago)
    async with app_session(tenant) as db:
        name = Principal(subject="pat", tenant_id=tenant, role=MEMBER_ROLE)
        member, _scope = await scope_for_principal(db, name, upsert=True)
        assert member is not None
    assert (await _pat(app_session, tenant)).last_seen_at == long_ago
