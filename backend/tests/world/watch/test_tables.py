"""What somebody watches is theirs alone: no other member of the organisation reads it, an
administrator neither. Only the matcher reads across them, and changes nothing. In no
backup."""

from __future__ import annotations

import datetime as dt
import gzip
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, literal, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import EXCLUDED_TABLES
from oc8.collab.flow_finished import _open_since
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from tests.backup.test_restore_service import _kek, acme_tenant, actor  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_NAMES = ("world_watch", "world_watch_hit", "world_watch_cursor")
_THEIRS = (m.WorldWatch, m.WorldWatchHit)
#: In no word of an archive.
_RECORD = "RECORDMARK77"


async def _member(db: AsyncSession, tenant: uuid.UUID, **fields: Any) -> uuid.UUID:
    row = m.OrgMember(
        tenant_id=tenant, subject=uuid.uuid4().hex, subject_uuid=uuid.uuid4(), **fields
    )
    db.add(row)
    await db.flush()
    return row.id


async def _event(db: AsyncSession, tenant: uuid.UUID) -> uuid.UUID:
    at = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    connection = m.McpConnection(
        tenant_id=tenant, name=uuid.uuid4().hex, server_url="", transport="http"
    )
    db.add(connection)
    await db.flush()
    source = m.WorldSource(
        tenant_id=tenant, connection_id=connection.id, system_key="x", target="0" * 64
    )
    db.add(source)
    await db.flush()
    ref = m.WorldRef(
        tenant_id=tenant,
        source_id=source.id,
        entity="partner",
        record_id="7",
        kind="company",
        entry="x:contacts",
        name="Solar21",
        changed_there=at,
    )
    db.add(ref)
    await db.flush()
    row = m.WorldEvent(
        tenant_id=tenant, ref_id=ref.id, what="created", happened_at=at, origin=uuid.uuid4().hex
    )
    db.add(row)
    await db.flush()
    return row.id


def _watch(tenant: uuid.UUID, member: uuid.UUID, **fields: Any) -> m.WorldWatch:
    on = {"system_key": "x", "target": "0" * 64, "entity": "partner", "record_id": _RECORD}
    thing = {"kind": "thing", **on, "events": ["ticket:created"]}
    return m.WorldWatch(**{"tenant_id": tenant, "member_id": member, **thing, **fields})


async def _trigger(db: AsyncSession, tenant: uuid.UUID, member: uuid.UUID) -> uuid.UUID:
    row = m.Trigger(
        tenant_id=tenant,
        agent_id=uuid.uuid4(),
        kind="event",
        task_text=_RECORD,
        event_source="core",
        event_type="world.changed",
        event_config={"record_id": _RECORD},
        created_by_member_id=member,
    )
    db.add(row)
    await db.flush()
    return row.id


async def _fill(db: AsyncSession, tenant: uuid.UUID, member: uuid.UUID) -> uuid.UUID:
    """A watch of theirs with something that happened. Returns the event."""
    event = await _event(db, tenant)
    await bind_member(db, member)
    watch = _watch(tenant, member)
    db.add(watch)
    await db.flush()
    db.add(m.WorldWatchHit(tenant_id=tenant, member_id=member, watch_id=watch.id, event_id=event))
    await db.flush()
    await bind_member(db, None)
    return event


async def _counts(db: AsyncSession) -> list[int]:
    """By raw SQL, as the app's own role."""
    assert await db.scalar(text("SELECT current_user")) == "oc8_app"
    return [
        await db.scalar(text(f"SELECT count(*) FROM {one.__tablename__}")) or 0 for one in _THEIRS
    ]


async def test_only_the_member_sees_what_they_watch(app_session: AppSessionFactory) -> None:
    tenant, elsewhere = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        anna, admin = await _member(db, tenant), await _member(db, tenant, all_departments=True)
        await _fill(db, tenant, anna)
    async with app_session(tenant) as db:
        assert await _counts(db) == [0, 0]
        await bind_member(db, admin)
        assert await _counts(db) == [0, 0]
        for model in _THEIRS:
            assert (await db.execute(delete(model).returning(model.id))).all() == []
        await bind_member(db, anna)
        assert await _counts(db) == [1, 1]
    async with app_session(elsewhere) as db:
        await bind_member(db, anna)
        assert await _counts(db) == [0, 0]


async def test_the_matcher_reads_across_members_of_one_organisation(
    app_session: AppSessionFactory,
) -> None:
    tenant, elsewhere = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        for _ in range(2):
            await _fill(db, tenant, await _member(db, tenant))
    async with app_session(tenant) as db:
        assert await _counts(db) == [0, 0]
        await bind_watch_matcher(db)
        assert await _counts(db) == [2, 2]
    async with app_session(elsewhere) as db:
        await bind_watch_matcher(db)
        assert await _counts(db) == [0, 0]


async def test_the_matcher_ends_with_the_transaction() -> None:
    tenant = uuid.uuid4()
    async with tenant_session(tenant) as db:
        await _fill(db, tenant, await _member(db, tenant))
        await bind_watch_matcher(db)
        assert await _counts(db) == [1, 1]
        await db.commit()
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant)}
        )
        assert await db.scalar(text("SELECT current_setting('app.world_watching', true)")) == ""
        assert await _counts(db) == [0, 0]


async def test_the_matcher_stores_hits_and_changes_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _member(db, tenant)
        await _fill(db, tenant, anna)
        second = await _event(db, tenant)
        await bind_watch_matcher(db)
        watch = await db.scalar(select(m.WorldWatch.id))
        db.add(m.WorldWatchHit(tenant_id=tenant, member_id=anna, watch_id=watch, event_id=second))
        await db.flush()
        assert await _counts(db) == [1, 2]
        for model in _THEIRS:
            moved = update(model).values(created_at=func.now()).returning(model.id)
            assert (await db.execute(moved)).all() == []
            assert (await db.execute(delete(model).returning(model.id))).all() == []
        # Then the member's own hand.
        await bind_member(db, anna)
        assert len((await db.execute(delete(m.WorldWatchHit).returning(text("id")))).all()) == 2
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(tenant) as db:
            await bind_watch_matcher(db)
            db.add(_watch(tenant, anna))
            await db.flush()
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(uuid.uuid4()) as db:
            await bind_watch_matcher(db)
            hit = {"tenant_id": tenant, "member_id": anna, "watch_id": watch, "event_id": second}
            await db.execute(insert(m.WorldWatchHit).values(hit))


@pytest.mark.parametrize("bound", ["ben", None])
async def test_nobody_watches_for_another_member(
    app_session: AppSessionFactory, bound: str | None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna, ben = await _member(db, tenant), await _member(db, tenant)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(tenant) as db:
            await bind_member(db, ben if bound else None)
            db.add(_watch(tenant, anna))
            await db.flush()


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"kind": "other"}, "ck_world_watch_"),
        ({"record_id": None}, "ck_world_watch_on"),
        ({"open_only": True}, "ck_world_watch_on"),
        ({"list_kind": "ticket"}, "ck_world_watch_on"),
        ({"kind": "list"}, "ck_world_watch_on"),
        ({"events": []}, "ck_world_watch_events"),
        ({"events": ["ticket:created", None]}, "ck_world_watch_events"),
        ({"link_kind": "deal"}, "ck_world_watch_link"),
        ({"link_open": True}, "ck_world_watch_link"),
        ({"name": "n" * 201}, "ck_world_watch_name"),
    ],
)
async def test_what_no_watch_can_be(
    app_session: AppSessionFactory, fields: dict[str, Any], constraint: str
) -> None:
    tenant = uuid.uuid4()
    with pytest.raises(IntegrityError, match=constraint):
        async with app_session(tenant) as db:
            anna = await _member(db, tenant)
            await bind_member(db, anna)
            db.add(_watch(tenant, anna, **fields))
            await db.flush()


async def test_a_hit_is_there_once_and_of_one_watch_or_trigger(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna, ben = await _member(db, tenant), await _member(db, tenant)
        event, trigger = await _fill(db, tenant, anna), await _trigger(db, tenant, anna)
        other = await _event(db, tenant)
        await bind_member(db, anna)
        watch = await db.scalar(select(m.WorldWatch.id))
        await db.execute(
            insert(m.WorldWatchHit).values(
                tenant_id=tenant, member_id=anna, trigger_id=trigger, event_id=event
            )
        )
    for of, constraint in (
        ({"watch_id": watch}, "uq_world_watch_hit_watch"),
        ({"trigger_id": trigger}, "uq_world_watch_hit_trigger"),
        ({"watch_id": watch, "trigger_id": trigger}, "ck_world_watch_hit_one"),
        ({}, "ck_world_watch_hit_one"),
        # Nobody gets a hit of somebody else's watch.
        ({"watch_id": watch, "member_id": ben, "event_id": other}, "fk_world_watch_hit_watch"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            async with app_session(tenant) as db:
                await bind_watch_matcher(db)
                hit = {"tenant_id": tenant, "member_id": anna, "event_id": event, **of}
                await db.execute(insert(m.WorldWatchHit).values(hit))


@pytest.mark.parametrize("of", ["watch", "trigger"])
@pytest.mark.parametrize("has_hit", [True, False])
async def test_nobody_adds_a_hit_to_what_somebody_else_watches(
    app_session: AppSessionFactory, of: str, has_hit: bool
) -> None:
    """Refused alike whether or not there is one: it would tell of theirs, and stand in the
    way of it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna, ben = await _member(db, tenant), await _member(db, tenant)
        await _fill(db, tenant, anna)
        event = await _event(db, tenant)
        await bind_member(db, anna)
        ids = {
            "watch": await db.scalar(select(m.WorldWatch.id)),
            "trigger": await _trigger(db, tenant, anna),
        }
        theirs = {"tenant_id": tenant, "event_id": event, f"{of}_id": ids[of]}
        if has_hit:
            await db.execute(insert(m.WorldWatchHit).values(member_id=anna, **theirs))
    hit = pg_insert(m.WorldWatchHit).values(member_id=ben, **theirs)
    for tried in (hit, hit.on_conflict_do_nothing()):
        for bind in (lambda db: bind_member(db, ben), bind_watch_matcher):
            with pytest.raises(IntegrityError, match=f"fk_world_watch_hit_{of}"):
                async with app_session(tenant) as db:
                    await bind(db)
                    await db.execute(tried)
    # Hers still gets there.
    async with app_session(tenant) as db:
        await bind_watch_matcher(db)
        hers = pg_insert(m.WorldWatchHit).values(member_id=anna, **theirs)
        added = await db.execute(hers.on_conflict_do_nothing().returning(m.WorldWatchHit.id))
        assert len(added.all()) == (0 if has_hit else 1)


async def test_an_event_that_is_stored_late_is_behind_what_was_read(
    app_session: AppSessionFactory,
) -> None:
    """Its transaction began first and had written nothing when another one was read."""
    tenant, event = uuid.uuid4(), m.WorldEvent
    order = tuple_(event.stored_at, event.id)
    async with app_session(tenant) as late:
        assert await late.scalar(select(func.now())) is not None
        async with app_session(tenant) as db:
            first = await _event(db, tenant)
        async with app_session(tenant) as db:
            # The clock first: what begins to write after it was read is later than it.
            clock = (await db.execute(select(func.clock_timestamp()))).scalar_one()
            before = min(clock, await _open_since(db) or clock)
            query = select(event.stored_at, event.id).order_by(order)
            [cursor] = (await db.execute(query.where(event.stored_at < before))).all()
            assert cursor.id == first
        second = await _event(late, tenant)
    async with app_session(tenant) as db:
        after = tuple_(literal(cursor.stored_at), literal(cursor.id))
        assert list(await db.scalars(select(event.id).where(order > after))) == [second]


async def test_a_hit_is_to_be_told_then_told(app_session: AppSessionFactory) -> None:
    tenant, hit = uuid.uuid4(), m.WorldWatchHit
    async with app_session(tenant) as db:
        anna = await _member(db, tenant)
        await _fill(db, tenant, anna)
        await bind_member(db, anna)
        assert (await db.execute(select(hit.told_at, hit.tried_at))).one() == (None, None)
        told = update(hit).values(told_at=func.now(), tried_at=func.now()).returning(hit.id)
        assert len((await db.execute(told)).all()) == 1


@pytest.mark.parametrize("gone", ["member", "watch", "trigger", "event"])
async def test_what_goes_with_what(app_session: AppSessionFactory, gone: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _member(db, tenant)
        event, trigger = await _fill(db, tenant, anna), await _trigger(db, tenant, anna)
        await bind_member(db, anna)
        db.add(
            m.WorldWatchHit(tenant_id=tenant, member_id=anna, trigger_id=trigger, event_id=event)
        )
        await db.flush()
        rows, left = {
            "member": (delete(m.OrgMember).where(m.OrgMember.id == anna), [0, 0]),
            "watch": (delete(m.WorldWatch), [0, 1]),
            "trigger": (delete(m.Trigger).where(m.Trigger.id == trigger), [1, 1]),
            "event": (delete(m.WorldEvent), [1, 0]),
        }[gone]
        await db.execute(rows.execution_options(synchronize_session=False))
        assert await _counts(db) == left


async def test_one_cursor_of_an_organisation(app_session: AppSessionFactory) -> None:
    tenant, cursor = uuid.uuid4(), m.WorldWatchCursor
    where = {"tenant_id": tenant, "stored_at": func.now(), "event_id": uuid.uuid4()}
    async with app_session(tenant) as db:
        await db.execute(insert(cursor).values(where))
    with pytest.raises(IntegrityError, match="uq_world_watch_cursor_tenant"):
        async with app_session(tenant) as db:
            await db.execute(insert(cursor).values(where))
    async with app_session(uuid.uuid4()) as db:
        assert (await db.scalars(select(cursor))).all() == []


async def test_what_somebody_watches_is_in_no_archive(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
) -> None:
    """Also not what starts an agent, which is a trigger. Other triggers are."""
    assert set(_NAMES) <= EXCLUDED_TABLES
    async with app_session(acme_tenant) as db:
        anna = await _member(db, acme_tenant)
        await _fill(db, acme_tenant, anna)
        watched = await _trigger(db, acme_tenant, anna)
        kept = m.Trigger(
            tenant_id=acme_tenant,
            agent_id=uuid.uuid4(),
            kind="event",
            task_text="TASKMARK",
            event_source="core",
            event_type="signal.received",
        )
        schedule = m.Trigger(
            tenant_id=acme_tenant,
            agent_id=uuid.uuid4(),
            kind="cron",
            task_text="CRONMARK",
            cron_expression="0 7 * * *",
        )
        note = m.WorldNote(
            tenant_id=acme_tenant,
            system_key="x",
            target="0" * 64,
            entity="partner",
            record_id="7",
            text="They pay late",
            by_agent=False,
            member_id=anna,
            shared_from="mail",
        )
        db.add_all([kept, schedule, note])
        await db.flush()
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
    plain = gzip.decompress(archive)
    assert _RECORD.encode() not in plain and b"world.changed" not in plain
    assert b"TASKMARK" in plain and b"CRONMARK" in plain
    async with app_session(acme_tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme_tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=actor,
        )
    async with app_session(acme_tenant) as db:
        ids = set(await db.scalars(select(m.Trigger.id)))
        assert {kept.id, schedule.id} <= ids and watched not in ids
        assert await db.scalar(select(m.WorldNote.shared_from)) == "mail"
        await bind_watch_matcher(db)
        assert await _counts(db) == [0, 0]
