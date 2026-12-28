"""`remove_tenant` deletes an organisation and every row, object and cache entry
it owns, and nothing of any other organisation's."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import uuid
from collections import defaultdict
from typing import Any

import pytest
import redis.asyncio as redis
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    Numeric,
    Table,
    Text,
    Uuid,
    insert,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.tables import table_by_name
from oc8.config import get_settings
from oc8.db.base import Base
from oc8.models._mixins import TenantMixin
from oc8.runtime.states import RunState
from oc8.storage import s3
from oc8.tenants.provision import create_tenant
from oc8.tenants.removal import remove_tenant
from tests.tenants.conftest import OwnerSessionFactory

pytestmark = pytest.mark.asyncio

#: A table only this test creates. Its rows must go too, which shows that
#: removal finds tables by their `tenant_id` column rather than from a list.
_PROBE_TABLE = "removal_probe_extra"

#: Values for columns whose CHECK constraint a generic value cannot satisfy.
_OVERRIDES: dict[tuple[str, str], Any] = {
    ("trigger", "kind"): "cron",
    ("trigger", "cron_expression"): "0 * * * *",
    # An agent's trigger, not a flow's, and one that polls no login.
    ("trigger", "agent_id"): uuid.uuid4(),
    ("trigger", "task_text"): "x",
    ("trigger", "event_target_credential_id"): None,
    ("trigger", "event_target_oauth_connection_id"): None,
    ("agent_run", "state"): RunState.QUEUED.value,
    # mode "user" must carry neither a connection nor a credential.
    ("agent_tool_access", "oauth_connection_id"): None,
    ("agent_tool_access", "credential_id"): None,
    ("agent_guardrail_rule_status", "check"): "pending",
    ("agent_data_release", "audience"): "department",
    ("approval_request", "agent_id"): uuid.uuid4(),
    # Shared with a member or a department, not both.
    ("data_board_share", "department_id"): None,
    # One login at most, and the two sides in their order.
    ("world_source", "oauth_connection_id"): None,
    ("world_correction", "a_system_key"): "a",
    ("world_correction", "b_system_key"): "b",
    # Of an agent, not of a person as well.
    ("world_note", "by_agent"): True,
    ("world_note", "member_id"): None,
    ("world_own_source", "oauth_connection_id"): None,
    # On a list, and what fits it is of the watch, not of a trigger as well.
    ("world_watch", "kind"): "list",
    ("world_watch", "list_kind"): "company",
    ("world_watch", "events"): ["company:created"],
    ("world_watch_hit", "trigger_id"): None,
}

_ANY_ARRAY = re.compile(r"\(\(?(\w+)\)?(?:::text)? = ANY \(\(?ARRAY\['([^']*)'")


def _tenant_tables() -> list[Table]:
    tables = {
        mapper.local_table.name: mapper.local_table
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, TenantMixin) and isinstance(mapper.local_table, Table)
    }
    return [tables[name] for name in sorted(tables)]


async def _allowed_values(db: AsyncSession) -> dict[tuple[str, str], str]:
    """The first allowed value of every `col = ANY (ARRAY[...])` CHECK."""
    rows = (
        await db.execute(
            text(
                """
                SELECT cl.relname, pg_get_constraintdef(c.oid)
                FROM pg_constraint c JOIN pg_class cl ON cl.oid = c.conrelid
                WHERE c.contype = 'c' AND c.connamespace = current_schema()::regnamespace
                """
            )
        )
    ).all()
    out: dict[tuple[str, str], str] = {}
    for table, definition in rows:
        for col, value in _ANY_ARRAY.findall(definition):
            out.setdefault((table, col), value)
    return out


async def _foreign_keys(db: AsyncSession) -> dict[tuple[str, str], str]:
    """(child table, child column) -> parent table, for every FK column that
    holds an id of the parent, and not what else a key of two columns compares."""
    rows = (
        await db.execute(
            text(
                """
                SELECT child.relname, a.attname, parent.relname
                FROM pg_constraint c
                JOIN pg_class child ON child.oid = c.conrelid
                JOIN pg_class parent ON parent.oid = c.confrelid
                JOIN LATERAL unnest(c.conkey, c.confkey) AS k(attnum, there) ON true
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                JOIN pg_attribute b ON b.attrelid = c.confrelid AND b.attnum = k.there
                WHERE c.contype = 'f' AND b.attname = 'id'
                  AND c.connamespace = current_schema()::regnamespace
                """
            )
        )
    ).all()
    return {(child, col): parent for child, col, parent in rows}


def _value_for(table: Table, column: Any, allowed: dict[tuple[str, str], str]) -> Any:
    key = (table.name, column.name)
    if key in _OVERRIDES:
        return _OVERRIDES[key]
    if key in allowed:
        return allowed[key]
    type_ = column.type
    if isinstance(type_, Uuid):
        return uuid.uuid4()
    if isinstance(type_, Boolean):
        return False
    if isinstance(type_, DateTime):
        return dt.datetime.now(tz=dt.UTC)
    if isinstance(type_, Date):
        return dt.date.today()
    if isinstance(type_, Integer | Float | Numeric):
        return 1
    if isinstance(type_, ARRAY):
        return []
    if isinstance(type_, JSONB | JSON):
        return {}
    if isinstance(type_, LargeBinary):
        return b"x"
    if isinstance(type_, Text) or type_.python_type is str:
        return f"v-{uuid.uuid4().hex[:12]}"
    raise AssertionError(f"no test value for {table.name}.{column.name} ({type_!r})")


async def _another_ref(db: AsyncSession, ref_id: uuid.UUID) -> uuid.UUID:
    """A join needs two references, and `_populate` makes one."""
    ref = table_by_name("world_ref")
    # Without what the database computes itself.
    stored = [column for column in ref.c if column.computed is None]
    row = dict((await db.execute(select(*stored).where(ref.c.id == ref_id))).one()._mapping)
    other = uuid.uuid4()
    await db.execute(insert(ref).values({**row, "id": other, "record_id": "another"}))
    return other


async def _populate(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """One row in every table that carries `TenantMixin`, parents first, each
    foreign key pointing at this tenant's own parent row."""
    allowed = await _allowed_values(db)
    fks = await _foreign_keys(db)
    tables = _tenant_tables()
    parents: dict[str, set[str]] = defaultdict(set)
    for (child, _col), parent in fks.items():
        if child != parent:
            parents[child].add(parent)

    inserted: dict[str, uuid.UUID] = {}
    remaining = list(tables)
    while remaining:
        ready = [t for t in remaining if parents[t.name] <= set(inserted) | {t.name}]
        assert ready, f"cannot order {[t.name for t in remaining]}"
        for table in ready:
            values: dict[str, Any] = {"tenant_id": tenant_id}
            for column in table.columns:
                if column.name == "tenant_id":
                    continue
                if (table.name, column.name) in _OVERRIDES:
                    values[column.name] = _OVERRIDES[(table.name, column.name)]
                    continue
                parent = fks.get((table.name, column.name))
                if parent is not None and parent in inserted:
                    values[column.name] = inserted[parent]
                    continue
                if column.nullable or column.server_default is not None:
                    continue
                if column.default is not None:
                    continue
                values[column.name] = _value_for(table, column, allowed)
            if table.name == "world_join":
                values["ref_a_id"], values["ref_b_id"] = sorted(
                    [inserted["world_ref"], await _another_ref(db, inserted["world_ref"])]
                )
            [key] = table.primary_key.columns
            row_id = (await db.execute(insert(table).values(**values).returning(key))).scalar_one()
            inserted[table.name] = row_id
            remaining.remove(table)


async def _rows_per_table(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, int]:
    names = (
        (
            await db.execute(
                text(
                    """
                    SELECT c.table_name
                    FROM information_schema.columns c
                    JOIN information_schema.tables t
                      ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                    WHERE c.table_schema = current_schema()
                      AND c.column_name = 'tenant_id'
                      AND t.table_type = 'BASE TABLE'
                    """
                )
            )
        )
        .scalars()
        .all()
    )
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = (
            await db.execute(
                text(f'SELECT count(*) FROM "{name}" WHERE tenant_id = :t'), {"t": tenant_id}
            )
        ).scalar_one()
    return counts


async def _new_tenant(owner_session: OwnerSessionFactory) -> uuid.UUID:
    async with owner_session() as db:
        created = await create_tenant(db, slug=f"rm-{uuid.uuid4().hex[:10]}", name="Removal")
        await _populate(db, created.tenant_id)
        await db.execute(
            text(f"INSERT INTO {_PROBE_TABLE} (tenant_id) VALUES (:t)"),
            {"t": created.tenant_id},
        )
    await s3.put_object(f"{created.tenant_id}/chat_message/a-hello.txt", b"hi", "text/plain")
    await s3.put_object(f"{created.tenant_id}/agent_run/b/c.txt", b"hi", "text/plain")
    client = redis.from_url(get_settings().redis_url)
    try:
        await client.set(f"deptcache:{created.tenant_id}:{uuid.uuid4()}:abc", "cached")
    finally:
        await client.aclose()
    return created.tenant_id


@pytest.fixture
async def probe_table(owner_session: OwnerSessionFactory) -> Any:
    async with owner_session() as db:
        await db.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {_PROBE_TABLE} "
                "(id bigserial PRIMARY KEY, tenant_id uuid NOT NULL)"
            )
        )
    yield _PROBE_TABLE
    async with owner_session() as db:
        await db.execute(text(f"DROP TABLE IF EXISTS {_PROBE_TABLE}"))


async def _keys(tenant_id: uuid.UUID) -> list[Any]:
    client = redis.from_url(get_settings().redis_url)
    try:
        return [k async for k in client.scan_iter(match=f"deptcache:{tenant_id}:*")]
    finally:
        await client.aclose()


async def _objects(tenant_id: uuid.UUID) -> list[str]:
    resp = s3._client().list_objects_v2(Bucket=s3._bucket(), Prefix=f"{tenant_id}/")
    return [o["Key"] for o in resp.get("Contents", [])]


async def test_removes_every_row_object_and_cache_entry_of_the_organisation(
    owner_session: OwnerSessionFactory,
    probe_table: str,
    minio_url: str,
    redis_url: str,
) -> None:
    tid = await _new_tenant(owner_session)
    async with owner_session() as db:
        before = await _rows_per_table(db, tid)
    # The population reached every TenantMixin table and the probe table.
    assert {t.name for t in _tenant_tables()} | {probe_table} <= {
        name for name, n in before.items() if n > 0
    }

    assert await remove_tenant(tid) is True

    async with owner_session() as db:
        after = await _rows_per_table(db, tid)
        org = await db.get(m.Organization, tid)
    assert {name: n for name, n in after.items() if n} == {}
    assert org is None
    assert await _objects(tid) == []
    assert await _keys(tid) == []


async def test_leaves_another_organisation_untouched(
    owner_session: OwnerSessionFactory,
    probe_table: str,
    minio_url: str,
    redis_url: str,
) -> None:
    doomed = await _new_tenant(owner_session)
    kept = await _new_tenant(owner_session)
    async with owner_session() as db:
        kept_before = await _rows_per_table(db, kept)

    assert await remove_tenant(doomed) is True

    async with owner_session() as db:
        assert await _rows_per_table(db, kept) == kept_before
        assert await db.get(m.Organization, kept) is not None
    assert len(await _objects(kept)) == 2
    assert len(await _keys(kept)) == 1


async def test_a_second_call_returns_false(
    owner_session: OwnerSessionFactory,
    probe_table: str,
    minio_url: str,
    redis_url: str,
) -> None:
    tid = await _new_tenant(owner_session)
    assert await remove_tenant(tid) is True
    assert await remove_tenant(tid) is False


async def test_an_unknown_organisation_returns_false(
    minio_url: str,
    redis_url: str,
) -> None:
    assert await remove_tenant(uuid.uuid4()) is False


async def _tenant_with_runs(
    owner_session: OwnerSessionFactory, *states: RunState
) -> tuple[uuid.UUID, dict[RunState, uuid.UUID]]:
    async with owner_session() as db:
        created = await create_tenant(db, slug=f"rm-{uuid.uuid4().hex[:10]}", name="Runs")
        tid = created.tenant_id
        agent_id = uuid.uuid4()
        runs: dict[RunState, uuid.UUID] = {}
        for state in states:
            run_id = uuid.uuid4()
            runs[state] = run_id
            db.add(
                m.AgentRun(
                    id=run_id, tenant_id=tid, agent_id=agent_id, state=state.value, context={}
                )
            )
    return tid, runs


async def _act_as_executor(
    owner_session: OwnerSessionFactory, run_id: uuid.UUID, *, delay: float = 0.3
) -> None:
    """What a running executor does: once the cancel row is there, wait a
    step, then mark its run interrupted."""
    while True:
        async with owner_session() as db:
            cancelled = (
                await db.execute(
                    select(m.RunCancellation.id).where(m.RunCancellation.run_id == run_id)
                )
            ).first()
        if cancelled is not None:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(delay)
    async with owner_session() as db:
        await db.execute(
            text("UPDATE agent_run SET state = 'interrupted' WHERE id = :r"), {"r": run_id}
        )


async def test_active_runs_are_cancelled_and_stopped_before_the_rows_go(
    owner_session: OwnerSessionFactory,
    minio_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every run that has not finished gets the same run_cancellation row the
    cancel endpoint writes, and removal waits until no run is still running
    before it deletes anything."""
    from oc8.tenants import removal

    monkeypatch.setattr(removal, "RUN_STOP_POLL_S", 0.05)
    tid, runs = await _tenant_with_runs(
        owner_session, RunState.QUEUED, RunState.RUNNING, RunState.DONE
    )

    seen: dict[uuid.UUID, str] = {}
    states_at_sweep: dict[uuid.UUID, str] = {}
    real_sweep = removal._delete_tenant_rows

    async def _spy(tenant_id: uuid.UUID) -> int:
        async with owner_session() as db:
            rows = (
                await db.execute(
                    select(m.RunCancellation.run_id, m.RunCancellation.cancellation_kind).where(
                        m.RunCancellation.tenant_id == tenant_id
                    )
                )
            ).all()
            states = (
                await db.execute(
                    select(m.AgentRun.id, m.AgentRun.state).where(m.AgentRun.tenant_id == tenant_id)
                )
            ).all()
        seen.update({run_id: kind for run_id, kind in rows})
        states_at_sweep.update({run_id: state for run_id, state in states})
        return await real_sweep(tenant_id)

    monkeypatch.setattr(removal, "_delete_tenant_rows", _spy)

    executor = asyncio.create_task(_act_as_executor(owner_session, runs[RunState.RUNNING]))
    assert await remove_tenant(tid) is True
    await executor
    assert seen == {
        runs[RunState.QUEUED]: "tenant_inactive",
        runs[RunState.RUNNING]: "tenant_inactive",
    }
    assert states_at_sweep[runs[RunState.RUNNING]] == "interrupted"


async def test_a_run_that_does_not_stop_in_time_aborts_the_removal(
    owner_session: OwnerSessionFactory,
    minio_url: str,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.tenants import removal

    monkeypatch.setattr(removal, "RUN_STOP_DEADLINE_S", 0.3)
    monkeypatch.setattr(removal, "RUN_STOP_POLL_S", 0.05)
    tid, runs = await _tenant_with_runs(owner_session, RunState.RUNNING)

    with pytest.raises(removal.TenantRemovalError, match="still running"):
        await remove_tenant(tid)

    # Nothing was deleted; the call can simply be repeated later.
    async with owner_session() as db:
        assert await db.get(m.Organization, tid) is not None
        assert await db.get(m.AgentRun, runs[RunState.RUNNING]) is not None
        assert (
            await db.execute(
                select(m.RunCancellation.id).where(
                    m.RunCancellation.run_id == runs[RunState.RUNNING]
                )
            )
        ).first() is not None


class _Refused(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _FakeSession:
    async def rollback(self) -> None:
        return None


async def test_run_cancellation_goes_only_after_agent_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While agent_run still has rows (here: its delete hit a lock timeout
    once), run_cancellation is kept, so a running executor can still see it."""
    from sqlalchemy.exc import OperationalError

    from oc8.tenants import removal

    done: list[str] = []
    attempts: dict[str, int] = defaultdict(int)

    async def _fake_delete(db: Any, table: str, tenant_id: uuid.UUID) -> int:
        attempts[table] += 1
        if table == "agent_run" and attempts[table] == 1:
            raise OperationalError("DELETE", {}, _Refused("55P03"))
        done.append(table)
        return 1

    monkeypatch.setattr(removal, "_delete_in_batches", _fake_delete)
    order = ["run_cancellation", "agent_run", "task"]
    await removal._sweep(_FakeSession(), uuid.uuid4(), order)  # type: ignore[arg-type]
    assert sorted(done) == sorted(order)
    assert done.index("run_cancellation") > done.index("agent_run")


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01", "23503"])
async def test_a_table_that_stays_refused_raises(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    from sqlalchemy.exc import DBAPIError

    from oc8.tenants import removal

    async def _fake_delete(db: Any, table: str, tenant_id: uuid.UUID) -> int:
        if table == "agent_run":
            raise DBAPIError("DELETE", {}, _Refused(sqlstate))
        return 1

    monkeypatch.setattr(removal, "_delete_in_batches", _fake_delete)
    with pytest.raises(removal.TenantRemovalError, match="agent_run"):
        await removal._sweep(_FakeSession(), uuid.uuid4(), ["agent_run", "task"])  # type: ignore[arg-type]


async def test_a_locked_row_is_retried_then_reported(
    owner_session: OwnerSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row another transaction keeps locked makes the delete give up after
    the lock timeout instead of waiting forever."""
    from oc8.tenants import removal

    monkeypatch.setattr(removal, "LOCK_TIMEOUT", "100ms")
    tid = uuid.uuid4()
    async with owner_session() as db:
        await db.execute(text("CREATE TABLE removal_probe_locked (tenant_id uuid NOT NULL)"))
        await db.execute(
            text("INSERT INTO removal_probe_locked (tenant_id) VALUES (:t)"), {"t": tid}
        )
    try:
        async with owner_session() as holder:
            await holder.execute(
                text("SELECT * FROM removal_probe_locked WHERE tenant_id = :t FOR UPDATE"),
                {"t": tid},
            )
            with pytest.raises(removal.TenantRemovalError, match="removal_probe_locked"):
                await removal._delete_tenant_rows(tid)
        assert await removal._delete_tenant_rows(tid) == 1
    finally:
        async with owner_session() as db:
            await db.execute(text("DROP TABLE removal_probe_locked"))


async def test_a_table_without_a_primary_key_is_scoped_to_the_organisation(
    owner_session: OwnerSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batches cross their size limit, the table has no primary key, and the
    other organisation's rows in the same table stay."""
    from oc8.tenants import removal

    monkeypatch.setattr(removal, "BATCH_SIZE", 2)
    doomed, kept = uuid.uuid4(), uuid.uuid4()
    async with owner_session() as db:
        await db.execute(text("CREATE TABLE removal_probe_nopk (tenant_id uuid NOT NULL)"))
        for tid, n in ((doomed, 5), (kept, 3)):
            for _ in range(n):
                await db.execute(
                    text("INSERT INTO removal_probe_nopk (tenant_id) VALUES (:t)"), {"t": tid}
                )
    try:
        assert await removal._delete_tenant_rows(doomed) == 5
        async with owner_session() as db:
            counts = dict(
                (
                    await db.execute(
                        text(
                            "SELECT tenant_id, count(*) FROM removal_probe_nopk GROUP BY tenant_id"
                        )
                    )
                ).all()
            )
        assert counts == {kept: 3}
    finally:
        async with owner_session() as db:
            await db.execute(text("DROP TABLE removal_probe_nopk"))


async def test_a_partitioned_table_is_emptied_through_its_partitions(
    owner_session: OwnerSessionFactory,
) -> None:
    """Row locations (ctid) repeat across partitions: the first row of each
    partition is (0,1). A delete by location through the partitioned parent
    would reach the other organisation's row in the other partition."""
    from oc8.tenants import removal

    doomed, kept = uuid.uuid4(), uuid.uuid4()
    async with owner_session() as db:
        await db.execute(
            text(
                "CREATE TABLE removal_probe_parted (tenant_id uuid NOT NULL, part int NOT NULL) "
                "PARTITION BY LIST (part)"
            )
        )
        for part in (1, 2):
            await db.execute(
                text(
                    f"CREATE TABLE removal_probe_parted_{part} "
                    f"PARTITION OF removal_probe_parted FOR VALUES IN ({part})"
                )
            )
        await db.execute(
            text("INSERT INTO removal_probe_parted VALUES (:d, 1), (:k, 2)"),
            {"d": doomed, "k": kept},
        )
    try:
        async with owner_session() as db:
            assert "removal_probe_parted" not in await removal._tenant_tables(db)
            assert "removal_probe_parted_1" in await removal._tenant_tables(db)
        await removal._delete_tenant_rows(doomed)
        async with owner_session() as db:
            left = (
                (await db.execute(text("SELECT tenant_id FROM removal_probe_parted")))
                .scalars()
                .all()
            )
        assert left == [kept]
    finally:
        async with owner_session() as db:
            await db.execute(text("DROP TABLE removal_probe_parted"))
