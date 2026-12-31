"""A token outlives the member it names. Whoever was removed, or whose address a restore gave
to somebody else, does nothing more with it: nobody is made a member by it, and it opens no
other member's place."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import jwt
import pytest
from asgi_lifespan import LifespanManager
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from oc8 import models as m
from oc8.auth import Principal, get_identity_provider
from oc8.authz.authority import resolve_authority
from oc8.authz.scope import scope_for_principal, subject_uuid_for
from oc8.config import get_settings
from oc8.main import create_app
from tests.backup.test_restore_service import _kek  # noqa: F401
from tests.backup.test_sign_in_stays_as_it_is_today import _restore, _set_up
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio
DORA = "dora@example.com"
AFTER = 10
#: Doors of every kind: what a person sees, what makes something for them, what keeps the
#: session or its second factor going.
DOORS = [
    ("GET", "/me"),
    ("GET", "/copilot/main-session"),
    ("GET", "/agents"),
    ("GET", "/channels/mine"),
    ("POST", "/channels/telegram/link"),
    ("POST", "/auth/session/renew"),
    ("POST", "/auth/totp/enroll"),
]


@pytest.fixture
async def http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t/api/v1") as c:
            yield c


def jwt_time(ago: int) -> int:
    return int(dt.datetime.now(dt.UTC).timestamp()) - ago


def _token(tenant: uuid.UUID, address: str = DORA, *, ago: int = 60, **claims: Any) -> str:
    settings = get_settings()
    at = int(dt.datetime.now(dt.UTC).timestamp()) - ago
    said = {
        "sub": address,
        "tenant_id": str(tenant),
        "role": "org_admin",
        "iat": at,
        "auth_time": at,
        "exp": at + 3600,
        **claims,
    }
    return jwt.encode(said, settings.jwt_secret, algorithm=settings.jwt_alg)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _join(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    async with app_session(tenant) as db:
        if await db.get(m.Organization, tenant) is None:
            db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:12]}", name="A", region="eu"))
            await db.flush()
        row = m.OrgMember(tenant_id=tenant, subject=DORA, subject_uuid=subject_uuid_for(DORA))
        db.add(row)
        await db.flush()
        return row.id


async def _remove(app_session: AppSessionFactory, tenant: uuid.UUID, member: uuid.UUID) -> None:
    """Half a minute ago: `_token` signs in a minute ago, or `AFTER` it."""
    async with app_session(tenant) as db:
        at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=30)
        (await db.get_one(m.OrgMember, member)).deleted_at = at


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[int]:
    async with app_session(tenant) as db:
        return [
            await db.scalar(select(func.count()).select_from(of)) or 0
            for of in (m.OrgMember, m.ChatSession, m.ApprovalChannelBinding)
        ]


@pytest.mark.parametrize("added_again", [False, True])
async def test_a_removed_member_does_nothing_more_with_the_old_token(
    app_session: AppSessionFactory, http: AsyncClient, added_again: bool
) -> None:
    tenant = uuid.uuid4()
    member = await _join(app_session, tenant)
    old = _token(tenant)
    assert (await http.get("/me", headers=_bearer(old))).status_code == 200
    await _remove(app_session, tenant, member)
    if added_again:
        await _join(app_session, tenant)
    before = await _rows(app_session, tenant)
    # A renewal carries the sign-in over: a token issued since is the same one.
    for token in (old, _token(tenant, ago=AFTER, auth_time=jwt_time(60))):
        for method, path in DOORS:
            answer = await http.request(method, path, headers=_bearer(token), json={})
            assert answer.status_code == 401, (path, answer.text)
    assert await _rows(app_session, tenant) == before


@pytest.mark.parametrize("added_again", [False, True])
async def test_a_sign_in_after_the_removal_counts(
    app_session: AppSessionFactory, http: AsyncClient, added_again: bool
) -> None:
    """Whoever was added again; and, as ever, whoever an outside directory still lets in."""
    tenant = uuid.uuid4()
    await _remove(app_session, tenant, await _join(app_session, tenant))
    if added_again:
        await _join(app_session, tenant)
    assert (await http.get("/me", headers=_bearer(_token(tenant, ago=AFTER)))).status_code == 200
    assert (await _rows(app_session, tenant))[0] == 2


async def test_other_organisations_and_first_visits_are_untouched(
    app_session: AppSessionFactory, http: AsyncClient
) -> None:
    here, there = uuid.uuid4(), uuid.uuid4()
    await _remove(app_session, here, await _join(app_session, here))
    await _remove(app_session, there, await _join(app_session, there))
    async with app_session(there) as db:
        await db.delete((await db.scalars(select(m.OrgMember))).one())
    assert (await http.get("/me", headers=_bearer(_token(there)))).status_code == 200
    assert (await http.get("/me", headers=_bearer(_token(here, "new@x.io")))).status_code == 200


async def test_the_live_feed_is_closed_to_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    await _remove(app_session, tenant, await _join(app_session, tenant))
    with TestClient(create_app()) as client, pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(f"/api/v1/events/ws?token={_token(tenant)}"):
            pass
    assert closed.value.code == 1008


@pytest.mark.parametrize("upsert", [True, False])
async def test_a_removal_while_the_request_runs(
    app_session: AppSessionFactory, upsert: bool
) -> None:
    from oc8.authz.sign_in import admit

    tenant = uuid.uuid4()
    member = await _join(app_session, tenant)
    who = get_identity_provider().verify(_token(tenant))
    async with app_session(tenant) as db:
        await admit(db, who)
        await _remove(app_session, tenant, member)
        with pytest.raises(HTTPException) as refused:
            await scope_for_principal(db, who, upsert=upsert)
        assert refused.value.status_code == 401
        assert await db.scalar(select(func.count()).select_from(m.OrgMember)) == 1


async def test_a_gated_request_asks_once(app_session: AppSessionFactory) -> None:
    from oc8.authz.sign_in import admit

    tenant = uuid.uuid4()
    member = await _join(app_session, tenant)
    who = get_identity_provider().verify(_token(tenant))
    asked: list[str] = []
    async with app_session(tenant) as db:
        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", lambda *a: asked.append(a[2]))
        await admit(db, who)
        authority = await resolve_authority(db, who)
    assert authority.member is not None and authority.member.id == member
    assert len(asked) == 1, asked


@pytest.mark.usefixtures("_kek")
async def test_after_a_restore_no_token_becomes_another_member(
    app_session: AppSessionFactory, http: AsyncClient
) -> None:
    tenant = uuid.uuid4()
    anna, ben, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, ben.id)).deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        # Anna took the address over, and somebody came who is not in the backup.
        mine = await db.get_one(m.OrgMember, anna.id)
        mine.subject, mine.subject_uuid = ben.subject, subject_uuid_for(ben.subject)
    await _join(app_session, tenant)
    gone = await _join_and_remove(app_session, tenant, "eve@example.com")
    await _restore(app_session, tenant, archive)
    before = await _rows(app_session, tenant)
    for address in (anna.subject, ben.subject, DORA, gone):
        answer = await http.get("/me", headers=_bearer(_token(tenant, address)))
        assert answer.status_code == 401, address
    assert await _rows(app_session, tenant) == before
    # A second restore forgets none of it.
    await _restore(app_session, tenant, archive)
    for address in (DORA, gone):
        answer = await http.get("/me", headers=_bearer(_token(tenant, address)))
        assert answer.status_code == 401, address
    await asyncio.sleep(1.1)
    fresh = _token(tenant, ben.subject, ago=0)
    assert (await http.get("/me", headers=_bearer(fresh))).status_code == 200


async def _join_and_remove(app_session: AppSessionFactory, tenant: uuid.UUID, address: str) -> str:
    async with app_session(tenant) as db:
        db.add(
            m.OrgMember(
                tenant_id=tenant,
                subject=address,
                subject_uuid=subject_uuid_for(address),
                deleted_at=dt.datetime.now(dt.UTC),
            )
        )
    return address


@pytest.mark.usefixtures("_kek")
async def test_whoever_a_restore_leaves_alone_stays_signed_in(
    app_session: AppSessionFactory, http: AsyncClient
) -> None:
    tenant = uuid.uuid4()
    anna, _, archive = await _set_up(app_session, tenant)
    await _restore(app_session, tenant, archive)
    mine = _bearer(_token(tenant, anna.subject))
    assert (await http.get("/me", headers=mine)).status_code == 200


async def test_an_outside_directorys_token_counts_from_its_issue() -> None:
    from oc8.auth.provider import with_start

    who = Principal(subject=DORA, tenant_id=uuid.uuid4(), role="member")
    at = jwt_time(0)
    token = _token(who.tenant_id, ago=0, iat=at, auth_time=at - 5000)
    assert with_start(who.model_copy(), token).started_at == at
    assert with_start(who.model_copy(), "opaque").started_at is None
    assert "started" not in with_start(who, token).model_dump_json()


async def _named(
    app_session: AppSessionFactory, tenant: uuid.UUID, address: str, name: str
) -> uuid.UUID:
    async with app_session(tenant) as db:
        row = m.OrgMember(
            tenant_id=tenant,
            subject=address,
            subject_uuid=subject_uuid_for(address),
            display_name=name,
        )
        db.add(row)
        await db.flush()
        return row.id


@pytest.mark.parametrize("taken", [False, True])
async def test_a_former_address_opens_nothing(
    app_session: AppSessionFactory, http: AsyncClient, taken: bool
) -> None:
    tenant = uuid.uuid4()
    dora = await _join(app_session, tenant)
    await _named(app_session, tenant, "admin@x.io", "Admin")
    old, admin = _token(tenant), _bearer(_token(tenant, "admin@x.io"))
    renamed = await http.put(
        f"/members/{dora}/subject", json={"subject": "dora@new.io"}, headers=admin
    )
    assert renamed.status_code == 200, renamed.text
    if taken:
        await _named(app_session, tenant, DORA, "Ben")
    before = await _rows(app_session, tenant)
    for method, path in DOORS:
        answer = await http.request(method, path, headers=_bearer(old), json={})
        assert answer.status_code == 401, (path, answer.text)
    assert await _rows(app_session, tenant) == before
    # What marks the end is nobody to anyone who lists, and stands in no one's way.
    listed = (await http.get("/members", headers=admin)).json()
    assert {one["subject"] for one in listed["items"]} == {
        "admin@x.io",
        "dora@new.io",
        *([DORA] if taken else []),
    }
    if not taken:
        back = await http.put(f"/members/{dora}/subject", json={"subject": DORA}, headers=admin)
        assert back.status_code == 200, back.text
        assert (await http.get("/me", headers=_bearer(old))).status_code == 401


async def test_an_administrator_who_renames_themself_leaves_no_second_member(
    app_session: AppSessionFactory, http: AsyncClient
) -> None:
    tenant = uuid.uuid4()
    dora = await _join(app_session, tenant)
    mine = _bearer(_token(tenant))
    answer = await http.put(f"/members/{dora}/subject", json={"subject": "d@x.io"}, headers=mine)
    assert answer.status_code == 200, answer.text
    async with app_session(tenant) as db:
        live = await db.scalars(select(m.OrgMember.id).where(m.OrgMember.deleted_at.is_(None)))
        assert live.all() == [dora]
        event_of = select(m.AuditEvent.actor_id).where(
            m.AuditEvent.action == "member.subject_renamed"
        )
        assert (await db.scalars(event_of)).all() == [dora]
    assert (await http.get("/me", headers=mine)).status_code == 401


@pytest.mark.usefixtures("_kek")
async def test_a_sign_in_while_a_restore_runs_is_over_after_it(
    app_session: AppSessionFactory, http: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.backup import service

    tenant = uuid.uuid4()
    _, _, archive = await _set_up(app_session, tenant)
    await _join(app_session, tenant)
    during: list[str] = []
    settle = service.settle

    async def _settle(*args: Any) -> None:
        await asyncio.sleep(1.1)
        during.append(_token(tenant, ago=0))
        await settle(*args)

    monkeypatch.setattr(service, "settle", _settle)
    await _restore(app_session, tenant, archive)
    assert (await http.get("/me", headers=_bearer(during[0]))).status_code == 401
    # What marks the end is not one who comes back with the next restore.
    assert await _restore(app_session, tenant, archive) == []
