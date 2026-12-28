"""The tables of the map: held to their organisation, gone with the connection,
kept without a dangling id when a run, a member or an approval goes, and left
out of the backup."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import Row, Table, delete, func, insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import EXCLUDED_TABLES, exported_tables, table_by_name
from oc8.db.base import Base
from oc8.tenants.removal import remove_tenant
from tests.backup.test_restore_service import _kek, acme_tenant, actor  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_NOW = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
_MARK = {"data_areas": ["x:sales"], "data_areas_read_by": [f"{uuid.UUID(int=1)} x:sales"]}

#: Gone with the connection, in the order of their rows below.
_OF_THE_CONNECTION = (
    "world_source",
    "world_cursor",
    "world_ref",
    "world_key",
    "world_link",
    "world_join",
    "world_event",
    "world_touch",
)
#: What people and agents said, which is the organisation's own.
_KEPT = ("world_correction", "world_note")
_ALL = (*_OF_THE_CONNECTION, *_KEPT)


def _stored(table: Table, row: Row[Any]) -> dict[str, Any]:
    """A row as it can be inserted again: without what the database computes."""
    return {name: row._mapping[name] for name, c in table.c.items() if c.computed is None}


@dataclass(frozen=True)
class Filled:
    tenant: uuid.UUID
    connection: uuid.UUID
    login: uuid.UUID
    member: uuid.UUID
    run: uuid.UUID
    approval: uuid.UUID
    company: uuid.UUID
    order: uuid.UUID


async def _fill(db: AsyncSession, tenant: uuid.UUID) -> Filled:
    """One row at least in every table of the map."""
    member = m.OrgMember(tenant_id=tenant, subject=uuid.uuid4().hex, subject_uuid=uuid.uuid4())
    connection = m.McpConnection(tenant_id=tenant, name="x", server_url="", transport="http")
    login = m.Credential(tenant_id=tenant, name="reader", credential_type="x")
    agent = uuid.uuid4()
    run = m.AgentRun(tenant_id=tenant, agent_id=agent, state="done")
    approval = m.ApprovalRequest(
        tenant_id=tenant, agent_id=agent, action_type="tool_call", status="approved"
    )
    db.add_all([member, connection, login, run, approval])
    await db.flush()
    source = m.WorldSource(
        tenant_id=tenant,
        connection_id=connection.id,
        system_key="x",
        target="0" * 64,
        credential_id=login.id,
        switched_on_by=member.id,
    )
    db.add(source)
    await db.flush()
    refs = [
        m.WorldRef(
            tenant_id=tenant,
            source_id=source.id,
            entity=entity,
            record_id="7",
            kind=kind,
            entry=f"x:{area}",
            name="Solar21",
            changed_there=_NOW,
        )
        for entity, kind, area in (("partner", "company", "contacts"), ("sale", "order", "sales"))
    ]
    db.add_all([m.WorldCursor(tenant_id=tenant, source_id=source.id, entity="partner"), *refs])
    await db.flush()
    company, order = (ref.id for ref in refs)
    first, second = sorted((company, order))
    db.add_all(
        [
            m.WorldKey(tenant_id=tenant, ref_id=company, rule="vat", value="DE1"),
            m.WorldLink(
                tenant_id=tenant,
                from_ref_id=order,
                kind="belongs_to",
                to_entity="partner",
                to_record_id="7",
                to_ref_id=company,
            ),
            m.WorldJoin(
                tenant_id=tenant, ref_a_id=first, ref_b_id=second, rule="vat", certainty="sure"
            ),
            m.WorldEvent(
                tenant_id=tenant,
                ref_id=order,
                what="changed",
                happened_at=_NOW,
                origin="call-1",
                data_rights=_MARK,
                run_id=run.id,
                approval_id=approval.id,
                member_id=member.id,
            ),
            m.WorldTouch(
                tenant_id=tenant,
                run_id=run.id,
                connection_id=connection.id,
                login_key=login.id,
                target="0" * 64,
                entity="sale",
                record_id="7",
                action="changed",
            ),
            m.WorldCorrection(
                tenant_id=tenant,
                a_system_key="x",
                a_target="0" * 64,
                a_entity="partner",
                a_record_id="7",
                b_system_key="y",
                b_target="1" * 64,
                b_entity="contact",
                b_record_id="9",
                verdict="different",
                member_id=member.id,
            ),
            m.WorldNote(
                tenant_id=tenant,
                system_key="x",
                target="0" * 64,
                entity="partner",
                record_id="7",
                text="They pay late",
                by_agent=True,
                run_id=run.id,
                data_rights=_MARK,
            ),
        ]
    )
    await db.flush()
    return Filled(tenant, connection.id, login.id, member.id, run.id, approval.id, company, order)


async def _count(db: AsyncSession, table: Table) -> int:
    return (await db.execute(select(func.count()).select_from(table))).scalar_one()


async def _counts(db: AsyncSession) -> dict[str, int]:
    return {name: await _count(db, table_by_name(name)) for name in _ALL}


_FULL = {**dict.fromkeys(_ALL, 1), "world_ref": 2}


async def test_every_table_of_the_map_is_tested_here() -> None:
    # Those of single members: `tests.world.own.test_tables`, `tests.world.watch.test_tables`.
    personal = ("world_own_", "world_watch")
    shared = {name for name in Base.metadata.tables if not name.startswith(personal)}
    assert {name for name in shared if name.startswith("world_")} == set(_ALL)


@pytest.mark.parametrize("name", _ALL)
async def test_a_row_of_another_organisation_is_not_seen(
    app_session: AppSessionFactory, name: str
) -> None:
    here, there = uuid.uuid4(), uuid.uuid4()
    table = table_by_name(name)
    async with app_session(here) as db:
        await _fill(db, here)
        assert await _count(db, table) == _FULL[name]
        row = _stored(table, (await db.execute(select(table).limit(1))).one())
    async with app_session(there) as db:
        assert await _count(db, table) == 0
        assert (await db.execute(delete(table).returning(table.c.id))).all() == []
    async with app_session(here) as db:
        assert await _count(db, table) == _FULL[name]
    # Nor written for it.
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(there) as db:
            await db.execute(insert(table).values({**row, "id": uuid.uuid4()}))


async def test_only_what_was_said_is_in_the_backup() -> None:
    assert {name for name in exported_tables() if name.startswith("world_")} == set(_KEPT)
    assert set(_OF_THE_CONNECTION) <= EXCLUDED_TABLES


async def test_a_restore_brings_what_was_said_and_no_map(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
) -> None:
    async with app_session(acme_tenant) as db:
        filled = await _fill(db, acme_tenant)
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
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
        assert await _counts(db) == {**dict.fromkeys(_ALL, 0), **dict.fromkeys(_KEPT, 1)}
        note = (await db.scalars(select(m.WorldNote))).one()
        assert (note.text, note.by_agent, note.data_rights) == ("They pay late", True, _MARK)
        restored = (await db.scalars(select(m.WorldCorrection))).one()
        assert (restored.verdict, restored.member_id) == ("different", filled.member)
        assert (restored.a_target, restored.b_target) == ("0" * 64, "1" * 64)
        assert await db.get(m.McpConnection, filled.connection) is not None


async def test_the_connection_takes_its_map_with_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        gone = await _fill(db, tenant)
        await _fill_second_connection(db, tenant)
        assert (await _counts(db))["world_source"] == 2
        await db.execute(delete(m.McpConnection).where(m.McpConnection.id == gone.connection))
        # A correction names records, not rows, and outlives a refill.
        assert await _counts(db) == {
            **dict.fromkeys(_ALL, 0),
            "world_source": 1,
            "world_ref": 1,
            **dict.fromkeys(_KEPT, 1),
        }


async def _fill_second_connection(db: AsyncSession, tenant: uuid.UUID) -> None:
    other = m.McpConnection(tenant_id=tenant, name="y", server_url="", transport="http")
    db.add(other)
    await db.flush()
    source = m.WorldSource(
        tenant_id=tenant, connection_id=other.id, system_key="y", target="1" * 64
    )
    db.add(source)
    await db.flush()
    db.add(
        m.WorldRef(
            tenant_id=tenant,
            source_id=source.id,
            entity="contact",
            record_id="9",
            kind="company",
            entry="y:contacts",
            name="Solar21",
            changed_there=_NOW,
        )
    )
    await db.flush()


async def test_a_run_a_member_and_an_approval_leave_the_history(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        filled = await _fill(db, tenant)
        for model, row in (
            (m.AgentRun, filled.run),
            (m.ApprovalRequest, filled.approval),
            (m.OrgMember, filled.member),
        ):
            await db.execute(delete(model).where(model.id == row))
        assert await _counts(db) == _FULL
        db.expire_all()
        event = (await db.scalars(select(m.WorldEvent))).one()
        assert (event.run_id, event.approval_id, event.member_id) == (None, None, None)
        # What the run had read still says who may see it.
        assert event.data_rights == _MARK
        assert (await db.scalars(select(m.WorldTouch.run_id))).one() is None
        assert (await db.scalars(select(m.WorldCorrection.member_id))).one() is None
        note = (await db.scalars(select(m.WorldNote))).one()
        assert (note.run_id, note.data_rights) == (None, _MARK)
        assert (await db.scalars(select(m.WorldSource.switched_on_by))).one() is None


async def test_a_removed_login_leaves_the_source_without_one(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        filled = await _fill(db, tenant)
        await db.execute(delete(m.Credential).where(m.Credential.id == filled.login))
        assert (await db.scalars(select(m.WorldSource.credential_id))).one() is None


async def test_a_record_that_goes_leaves_the_link_open(app_session: AppSessionFactory) -> None:
    """The link still names it, for when it comes back; its keys, joins and
    history go: nothing else says who may see them."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        filled = await _fill(db, tenant)
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == filled.company))
        link = (await db.execute(select(m.WorldLink.to_ref_id, m.WorldLink.to_record_id))).one()
        assert tuple(link) == (None, "7")
        counts = await _counts(db)
        assert (counts["world_key"], counts["world_join"], counts["world_event"]) == (0, 0, 1)
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == filled.order))
        counts = await _counts(db)
        assert (counts["world_link"], counts["world_event"], counts["world_touch"]) == (0, 0, 1)


@pytest.mark.parametrize(
    ("table", "values", "constraint"),
    [
        ("world_source", {}, "uq_world_source_connection"),
        ("world_cursor", {}, "uq_world_cursor_entity"),
        ("world_ref", {}, "uq_world_ref_record"),
        ("world_key", {}, "uq_world_key"),
        ("world_link", {}, "uq_world_link"),
        ("world_join", {}, "uq_world_join_pair"),
        ("world_correction", {"verdict": "same"}, "uq_world_correction_pair"),
        ("world_event", {"what": "created"}, "uq_world_event_origin"),
        ("world_source", {"state": "x"}, "ck_world_source_state"),
        ("world_cursor", {"phase": "x"}, "ck_world_cursor_phase"),
        ("world_key", {"rule": "x"}, "ck_world_key_rule"),
        ("world_join", {"certainty": "x"}, "ck_world_join_certainty"),
        ("world_correction", {"verdict": "x"}, "ck_world_correction_verdict"),
        ("world_touch", {"action": "x"}, "ck_world_touch_action"),
        ("world_ref", {"name": "n" * 501, "record_id": "8"}, "ck_world_ref_name"),
        # Another order of the same two would be a second, contradicting row.
        ("world_correction", {"a_system_key": "z"}, "ck_world_correction_order"),
    ],
)
async def test_what_a_table_refuses(
    app_session: AppSessionFactory, table: str, values: dict[str, str], constraint: str
) -> None:
    tenant, target = uuid.uuid4(), table_by_name(table)
    async with app_session(tenant) as db:
        await _fill(db, tenant)
        row = _stored(target, (await db.execute(select(target).limit(1))).one())
        with pytest.raises(IntegrityError, match=constraint):
            async with db.begin_nested():
                await db.execute(insert(target).values({**row, "id": uuid.uuid4(), **values}))


async def test_a_join_has_one_order_and_a_source_one_login(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _fill(db, tenant)
        for statement, constraint in (
            (
                "UPDATE world_join SET ref_a_id = ref_b_id, ref_b_id = ref_a_id",
                "ck_world_join_order",
            ),
            ("UPDATE world_join SET ref_a_id = ref_b_id", "ck_world_join_order"),
            ("UPDATE world_source SET oauth_connection_id = id", "ck_world_source_one_login"),
        ):
            with pytest.raises(IntegrityError, match=constraint):
                async with db.begin_nested():
                    await db.execute(text(statement))


@pytest.mark.parametrize("side", ["a_target", "b_target"])
async def test_the_same_ids_at_another_target_are_another_correction(
    app_session: AppSessionFactory, side: str
) -> None:
    """Record 7 of the test database is not record 7 of the live one."""
    tenant, table = uuid.uuid4(), table_by_name("world_correction")
    async with app_session(tenant) as db:
        await _fill(db, tenant)
        row = _stored(table, (await db.execute(select(table))).one())
        other = {**row, "id": uuid.uuid4(), side: "2" * 64, "verdict": "same"}
        await db.execute(insert(table).values(other))
        assert await _count(db, table) == 2


async def test_one_id_at_two_targets_can_be_corrected_in_one_order(
    app_session: AppSessionFactory,
) -> None:
    """Two databases of one system: only the target tells the sides apart."""
    tenant, table = uuid.uuid4(), table_by_name("world_correction")
    async with app_session(tenant) as db:
        await _fill(db, tenant)
        row = _stored(table, (await db.execute(select(table))).one())
        row |= {"b_system_key": "x", "b_entity": "partner", "b_record_id": "7"}
        await db.execute(insert(table).values({**row, "id": uuid.uuid4()}))
        turned = {"id": uuid.uuid4(), "a_target": "1" * 64, "b_target": "0" * 64}
        with pytest.raises(IntegrityError, match="ck_world_correction_order"):
            async with db.begin_nested():
                await db.execute(insert(table).values({**row, **turned}))


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("world_touch", "target"),
        ("world_correction", "a_target"),
        ("world_correction", "b_target"),
        # Nothing would say who may see it, and it would outlive the connection.
        ("world_event", "ref_id"),
        ("world_note", "target"),
        ("world_note", "by_agent"),
    ],
)
async def test_what_has_to_be_said(app_session: AppSessionFactory, table: str, column: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _fill(db, tenant)
        with pytest.raises(IntegrityError, match=f'"{column}".*not-null'):
            async with db.begin_nested():
                await db.execute(text(f"UPDATE {table} SET {column} = NULL"))


async def test_an_event_without_a_mark_holds_no_json_null(app_session: AppSessionFactory) -> None:
    """JSON null is neither "read nothing" nor a mark: a filter would trip."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        filled = await _fill(db, tenant)
        db.add(
            m.WorldEvent(
                tenant_id=tenant,
                ref_id=filled.order,
                what="created",
                happened_at=_NOW,
                origin="o",
                data_rights=None,
            )
        )
        await db.flush()
        missing = text("SELECT data_rights IS NULL FROM world_event WHERE origin = 'o'")
        assert (await db.execute(missing)).scalar_one() is True


async def test_an_organisations_removal_empties_the_map(
    app_session: AppSessionFactory, minio_url: str, redis_url: str
) -> None:
    gone, kept = uuid.uuid4(), uuid.uuid4()
    for tenant in (gone, kept):
        async with app_session(tenant) as db:
            await _fill(db, tenant)
    await remove_tenant(gone)
    async with app_session(gone) as db:
        assert await _counts(db) == dict.fromkeys(_ALL, 0)
    async with app_session(kept) as db:
        assert await _counts(db) == _FULL
