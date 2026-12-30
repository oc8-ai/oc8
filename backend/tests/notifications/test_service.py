# backend/tests/notifications/test_service.py
from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def _seed_members(
    app_session: AppSessionFactory, tenant: uuid.UUID, n: int
) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    async with app_session(tenant) as db:
        for _ in range(n):
            member = m.OrgMember(
                tenant_id=tenant, subject=f"u-{uuid.uuid4().hex}", subject_uuid=uuid.uuid4()
            )
            db.add(member)
            await db.flush()
            ids.append(member.id)
    return ids


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _fake_deliver(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(delivery, "deliver", _fake_deliver)
    return calls


async def _drain() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


async def _notify(
    db: Any, tenant: uuid.UUID, members: list[uuid.UUID], subject: uuid.UUID | None
) -> None:
    await service.notify(
        db,
        tenant_id=tenant,
        member_ids=members,
        kind="run.failed",
        subject_id=subject,
        title=("Run failed", "Lauf fehlgeschlagen"),
        body=("Agent X failed", "Agent X ist fehlgeschlagen"),
        link="/runs/1",
    )


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.MemberNotification]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(m.MemberNotification))).scalars().all())


async def test_notify_writes_one_row_per_member(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 2)
    subject = uuid.uuid4()
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, subject)
    await _drain()
    rows = await _rows(app_session, tenant)
    assert sorted(r.member_id for r in rows) == sorted(members)
    row = rows[0]
    assert row.kind == "run.failed"
    assert row.subject_id == subject
    assert row.title == {"en": "Run failed", "de": "Lauf fehlgeschlagen"}
    assert row.body == {"en": "Agent X failed", "de": "Agent X ist fehlgeschlagen"}
    assert row.link == "/runs/1"
    assert row.read_at is None


@pytest.mark.parametrize("with_subject", [True, False])
async def test_second_notify_for_unread_row_collapses(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]], with_subject: bool
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 1)
    subject = uuid.uuid4() if with_subject else None
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, subject)
    first = (await _rows(app_session, tenant))[0]
    async with app_session(tenant) as db:
        await service.notify(
            db,
            tenant_id=tenant,
            member_ids=members,
            kind="run.failed",
            subject_id=subject,
            title=("Run failed again", "Lauf erneut fehlgeschlagen"),
            body=("b", "b"),
            link="/runs/2",
        )
    await _drain()
    rows = await _rows(app_session, tenant)
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert rows[0].created_at > first.created_at
    assert rows[0].title["en"] == "Run failed again"
    assert rows[0].link == "/runs/2"


async def test_read_row_does_not_collapse(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 1)
    subject = uuid.uuid4()
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, subject)
    async with app_session(tenant) as db:
        row = (await db.execute(select(m.MemberNotification))).scalar_one()
        row.read_at = row.created_at
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, subject)
    await _drain()
    assert len(await _rows(app_session, tenant)) == 2


async def test_nothing_is_delivered_before_commit_and_once_after(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 2)
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, uuid.uuid4())
        await db.flush()
        await asyncio.sleep(0)
        assert service._background_tasks == set()
        assert delivered == []
    await _drain()
    assert len(delivered) == 1
    call = delivered[0]
    assert call["tenant_id"] == tenant
    assert sorted(call["member_ids"]) == sorted(members)
    assert call["kind"] == "run.failed"
    assert call["title"] == ("Run failed", "Lauf fehlgeschlagen")
    assert call["link"] == "/runs/1"
    assert call["classification"] == "internal"


async def test_rollback_delivers_nothing(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 1)
    with pytest.raises(RuntimeError):
        async with app_session(tenant) as db:
            await _notify(db, tenant, members, uuid.uuid4())
            raise RuntimeError("business failure after notify")
    # The session is reused after an explicit rollback: the staged delivery
    # must not survive into the next commit either.
    async with app_session(tenant) as db:
        await _notify(db, tenant, members, uuid.uuid4())
        await db.rollback()
    await _drain()
    assert delivered == []
    assert await _rows(app_session, tenant) == []


async def test_rolled_back_savepoint_delivers_nothing(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 2)
    async with app_session(tenant) as db:
        await _notify(db, tenant, [members[0]], uuid.uuid4())
        nested = await db.begin_nested()
        await _notify(db, tenant, [members[1]], uuid.uuid4())
        await nested.rollback()
        # A released savepoint is not the commit: delivery waits for the root.
        async with db.begin_nested():
            await _notify(db, tenant, [members[0]], uuid.uuid4())
        await asyncio.sleep(0)
        assert delivered == [] and service._background_tasks == set()
    await _drain()
    assert len(delivered) == 2
    assert all(c["member_ids"] == [members[0]] for c in delivered)


async def _flush_fails(db: AsyncSession) -> None:
    """A write the database refuses, in the flush itself: SQLAlchemy ends the
    flush's own transaction first, then the savepoint around it."""
    db.add(m.Department(tenant_id=uuid.uuid4(), name="Of another organisation"))
    await db.flush()


async def test_a_flush_failing_in_a_savepoint_drops_only_what_was_staged_in_it(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    """F2: the transaction commits, and so does what was staged before."""
    tenant = uuid.uuid4()
    before, inside, after = await _seed_members(app_session, tenant, 3)
    async with app_session(tenant) as db:
        await _notify(db, tenant, [before], uuid.uuid4())
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await _notify(db, tenant, [inside], uuid.uuid4())
                await _flush_fails(db)
        await _notify(db, tenant, [after], uuid.uuid4())
    await _drain()
    assert [c["member_ids"] for c in delivered] == [[before], [after]]


@pytest.mark.parametrize("outer_fails", [False, True])
async def test_a_flush_failing_in_a_nested_savepoint_leaves_the_outer_one_alone(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]], outer_fails: bool
) -> None:
    tenant = uuid.uuid4()
    before, released, outer, inner = await _seed_members(app_session, tenant, 4)
    async with app_session(tenant) as db:
        await _notify(db, tenant, [before], uuid.uuid4())
        try:
            async with db.begin_nested():
                async with db.begin_nested():
                    await _notify(db, tenant, [released], uuid.uuid4())
                await _notify(db, tenant, [outer], uuid.uuid4())
                with pytest.raises(DBAPIError):
                    async with db.begin_nested():
                        await _notify(db, tenant, [inner], uuid.uuid4())
                        await _flush_fails(db)
                if outer_fails:
                    await _flush_fails(db)
        except DBAPIError:
            assert outer_fails
    await _drain()
    kept = [[before]] if outer_fails else [[before], [released], [outer]]
    assert [c["member_ids"] for c in delivered] == kept


async def test_a_flush_failing_outside_any_savepoint_delivers_nothing(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    [member] = await _seed_members(app_session, tenant, 1)
    with pytest.raises(DBAPIError):
        async with app_session(tenant) as db:
            await _notify(db, tenant, [member], uuid.uuid4())
            await _flush_fails(db)
    await _drain()
    assert delivered == []


async def test_notify_without_members_is_a_noop(
    app_session: AppSessionFactory, delivered: list[dict[str, Any]]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _notify(db, tenant, [], uuid.uuid4())
    await _drain()
    assert delivered == []


async def test_the_app_ends_after_the_deliveries_it_began(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One left behind opened a new pool after the app had closed its own."""
    from asgi_lifespan import LifespanManager

    from oc8.db import engine
    from oc8.db.session import tenant_session
    from oc8.main import create_app

    tenant = uuid.uuid4()
    members = await _seed_members(app_session, tenant, 1)
    done: list[bool] = []

    async def slow(**_: Any) -> None:
        await asyncio.sleep(0.2)
        async with tenant_session(tenant) as db:
            await db.execute(select(1))
        done.append(True)

    monkeypatch.setattr(delivery, "deliver", slow)
    async with LifespanManager(create_app()):
        async with app_session(tenant) as db:
            await _notify(db, tenant, members, None)
        assert done == []
    at_the_end = list(done)
    await _drain()
    assert at_the_end == [True]
    assert engine._engine is None


async def test_the_wait_for_deliveries_stops_the_late_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also one that takes being stopped for a failed step and goes on with the next."""
    steps: list[str] = []

    async def stuck() -> None:
        for step in ("push", "messenger"):
            steps.append(step)
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                if step == "messenger":
                    raise

    async def stuck_at_once() -> None:
        await asyncio.sleep(60)

    late = [asyncio.create_task(work()) for work in (stuck, stuck_at_once)]
    for task in late:
        service._background_tasks.add(task)
        task.add_done_callback(service._background_tasks.discard)
    with caplog.at_level("WARNING", logger="oc8.notifications.service"):
        await service.wait_for_deliveries(within_s=0.05)
    assert steps == ["push", "messenger"]
    assert all(task.cancelled() for task in late)
    assert not service._background_tasks
    assert "2 notification deliveries were stopped" in caplog.text


async def test_the_waits_at_the_end_of_the_app_run_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One after the other they could outlast the time a container is given to stop."""
    from asgi_lifespan import LifespanManager

    from oc8.decide import service as decide_service
    from oc8.main import create_app
    from oc8.oauth import tokens

    waiting: set[str] = set()
    together = asyncio.Event()
    limits: list[float] = []

    def wait(name: str) -> Any:
        async def _wait(*, within_s: float) -> None:
            if name == "renewals":
                limits.append(within_s)
            waiting.add(name)
            if len(waiting) == 3:
                together.set()
            await asyncio.wait_for(together.wait(), 2)

        return _wait

    monkeypatch.setattr(decide_service, "wait_for_recordings", wait("recordings"))
    monkeypatch.setattr(service, "wait_for_deliveries", wait("deliveries"))
    monkeypatch.setattr(tokens, "wait_for_renewals", wait("renewals"))
    async with LifespanManager(create_app()):
        assert not waiting
    assert waiting == {"recordings", "deliveries", "renewals"}
    # Once more for a sign-in that one of the others began to renew, in what is left.
    assert limits[0] == tokens.BUSY_AFTER_S and limits[1] <= tokens.BUSY_AFTER_S
