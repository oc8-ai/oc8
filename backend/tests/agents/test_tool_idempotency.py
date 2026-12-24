"""Repeating a side-effectful tool call must not repeat the side effect.

Prerequisite for a self-driving runtime, not a nicety. Without checkpoints a
killed container restarts its task from the beginning, and for an agent that
writes to Odoo "from the beginning" means creating the quote a second time --
three identical quotes came out of exactly that kind of repetition on
2026-07-25. Idempotency is what makes restart-from-scratch survivable.

Scoped to the TASK, not the run: a resumed leg continues the same task but is
driven by a different run, so the task is the only key that survives a restart.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from oc8 import models as m
from oc8.agent.tool_idempotency import (
    SYSTEM_UNKNOWN,
    args_fingerprint,
    record_invocation,
    replayed_result,
)
from oc8.config import get_settings
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.data_rights.decide import Reader
from tests.conftest import AppSessionFactory

#: Nobody asked: gets an answer whose login nobody noted.
ANYONE = Reader(automatic=True)

pytestmark = pytest.mark.asyncio


async def _task(db: Any, tenant: uuid.UUID) -> m.Task:
    dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant, department_id=dept.id, name="Nora", status="running",
        narrowing={}, definition={}, presentation={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant, department_id=dept.id, assigned_agent_id=agent.id,
        title="Erstelle ein Angebot", state="in_progress",
    )
    db.add(task)
    await db.flush()
    return task


def test_the_fingerprint_ignores_key_order_but_not_values() -> None:
    """A harness may serialise the same arguments differently between attempts;
    that must still count as the same call. Different values must not."""
    a = args_fingerprint({"model": "sale.order", "qty": 20})
    b = args_fingerprint({"qty": 20, "model": "sale.order"})
    c = args_fingerprint({"model": "sale.order", "qty": 21})
    assert a == b
    assert a != c


async def test_a_repeated_write_returns_the_first_result_without_acting_again(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        task = await _task(db, tenant)
        args = {"model": "sale.order", "values": {"partner_id": 7}}

        assert await replayed_result(
            db, tenant_id=tenant, task_id=task.id, tool="create_record", arguments=args,
            reader=ANYONE,
        ) is None

        await record_invocation(
            db, tenant_id=tenant, task_id=task.id, tool="create_record",
            arguments=args, result="created id=28",
        )

        again = await replayed_result(
            db, tenant_id=tenant, task_id=task.id, tool="create_record", arguments=args,
            reader=ANYONE,
        )
    assert again is not None
    assert "created id=28" in again
    # The model must be TOLD it is a replay, or it will report having created a
    # second quote that does not exist.
    assert "replay" in again.lower()


async def test_a_different_argument_is_a_different_call(
    app_session: AppSessionFactory,
) -> None:
    """Two genuinely different quotes in one task must both go through."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        task = await _task(db, tenant)
        await record_invocation(
            db, tenant_id=tenant, task_id=task.id, tool="create_record",
            arguments={"qty": 20}, result="id=1",
        )
        other = await replayed_result(
            db, tenant_id=tenant, task_id=task.id, tool="create_record",
            arguments={"qty": 21},
            reader=ANYONE,
        )
    assert other is None


async def test_another_task_is_not_deduplicated_against_this_one(
    app_session: AppSessionFactory,
) -> None:
    """Two tasks legitimately create the same quote for the same customer."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        first = await _task(db, tenant)
        second = await _task(db, tenant)
        args = {"model": "sale.order", "values": {"partner_id": 7}}
        await record_invocation(
            db, tenant_id=tenant, task_id=first.id, tool="create_record",
            arguments=args, result="id=1",
        )
        assert await replayed_result(
            db, tenant_id=tenant, task_id=second.id, tool="create_record", arguments=args,
            reader=ANYONE,
        ) is None


async def test_recording_the_same_call_twice_does_not_explode(
    app_session: AppSessionFactory,
) -> None:
    """Two containers can race on a restart. The second writer must lose quietly
    rather than fail the run with a unique-violation."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        task = await _task(db, tenant)
        args = {"a": 1}
        await record_invocation(
            db, tenant_id=tenant, task_id=task.id, tool="create_record",
            arguments=args, result="first",
        )
        await record_invocation(
            db, tenant_id=tenant, task_id=task.id, tool="create_record",
            arguments=args, result="second",
        )
        got = await replayed_result(
            db, tenant_id=tenant, task_id=task.id, tool="create_record", arguments=args,
            reader=ANYONE,
        )
    assert got is not None
    # The FIRST result is what actually happened; the loser must not overwrite it.
    assert "first" in got


class _Systems:
    """One call of one task, on two connections of the agent."""

    def __init__(self, db: Any, tenant: uuid.UUID, task: m.Task) -> None:
        self.db = db
        self.call: dict[str, Any] = {
            "tenant_id": tenant,
            "task_id": task.id,
            "tool": "create_record",
            "arguments": {"a": 1},
        }

    async def connection(
        self, name: str = "odoo", *, url: str | None = None, **config: Any
    ) -> uuid.UUID:
        """A server added by hand, each its own unless told its `url`."""
        row = m.McpConnection(
            tenant_id=self.call["tenant_id"],
            name=name,
            server_url=url or f"https://{uuid.uuid4().hex}.test",
            transport="http",
            config=config,
        )
        self.db.add(row)
        await self.db.flush()
        return row.id

    async def retire(self, old: uuid.UUID, into: uuid.UUID) -> None:
        row = await self.db.get_one(m.McpConnection, old)
        row.config = {**row.config, RETIRED_KEY: str(into)}
        await self.db.flush()

    async def ran(self, on: uuid.UUID | None, result: str) -> None:
        await record_invocation(self.db, **self.call, result=result, connection_id=on)

    async def told(self, on: uuid.UUID | None) -> str | None:
        return await replayed_result(self.db, **self.call, reader=ANYONE, connection_id=on)


async def _systems(db: Any) -> _Systems:
    tenant = uuid.UUID(str(await db.scalar(select(func.current_setting("app.tenant_id")))))
    return _Systems(db, tenant, await _task(db, tenant))


async def test_each_connection_has_its_own_result(app_session: AppSessionFactory) -> None:
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        # Two of one name: where they point tells them apart.
        a, b = await call.connection(), await call.connection()
        await call.ran(a, "on a")
        assert await call.told(b) is None
        await call.ran(b, "on b")
        await call.ran(b, "on b again")
        await call.ran(a, "on a again")
        for on, result in ((a, "on a"), (b, "on b")):
            told = await call.told(on)
            assert told is not None and told.startswith(f"{result}\n") and "NO second" in told
            assert SYSTEM_UNKNOWN not in told
        # Nobody knows which one is asked for: it ran somewhere.
        assert await call.told(None) is not None


async def test_a_result_of_no_known_connection_stands_for_every_one(
    app_session: AppSessionFactory,
) -> None:
    """From before the connection was kept: rather refused than done twice."""
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        await call.ran(None, "somewhere")
        for on in (await call.connection(), await call.connection()):
            told = await call.told(on)
            assert told is not None and "somewhere" in told and SYSTEM_UNKNOWN in told


async def test_a_connection_made_anew_does_not_write_again(app_session: AppSessionFactory) -> None:
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        old = await call.connection()
        await call.ran(old, "done")
        await db.delete(await db.get_one(m.McpConnection, old))
        await db.flush()
        told = await call.told(await call.connection())
        assert told is not None and SYSTEM_UNKNOWN in told


@pytest.mark.parametrize("further", [False, True], ids=["first_system", "further_system"])
async def test_a_result_follows_its_connection_into_the_one_that_replaced_it(
    app_session: AppSessionFactory, further: bool
) -> None:
    """Over several hops, and also for a call that had run elsewhere before."""
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        old, between, now, other = [await call.connection() for _ in range(4)]
        if further:
            await call.ran(other, "on the other")
        await call.ran(old, "on the old")
        await call.retire(old, between)
        await call.retire(between, now)
        told = await call.told(now)
        assert told is not None and told.startswith("on the old\n")
        assert SYSTEM_UNKNOWN not in told  # it is this very one
        assert (await call.told(other) is not None) is further


async def test_a_result_whose_replacement_is_gone_stands_for_every_connection(
    app_session: AppSessionFactory,
) -> None:
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        a, b, lost = [await call.connection() for _ in range(3)]
        await call.ran(a, "done")
        for end in (uuid.uuid4(), lost):
            await call.retire(a, end)
            if end == lost:
                await call.retire(lost, a)  # each into the other: nowhere
            told = await call.told(b)
            assert told is not None and SYSTEM_UNKNOWN in told


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        # One capa's rows of one tool, whatever login each holds.
        (
            {"_plugin_name": "odoo_mcp", "env": {"URL": "a"}},
            {"_plugin_name": "odoo_mcp", "env": {"URL": "b"}},
            True,
        ),
        # The same capa under another name is a second system beside the first.
        ({"_plugin_name": "odoo_mcp"}, {"_plugin_name": "odoo_mcp", "name": "odoo_b"}, False),
        ({"_plugin_name": "odoo_mcp"}, {"_plugin_name": "jira_mcp"}, False),
        ({"_plugin_name": "odoo_mcp"}, {}, False),
        # Added by hand: where it points decides.
        ({"url": "https://x.test"}, {"url": "https://x.test"}, True),
        ({"url": "https://x.test"}, {"url": "https://y.test"}, False),
        ({"url": "https://x.test"}, {"url": "https://x.test", "env": {"DB": "b"}}, False),
    ],
)
async def test_two_live_rows_count_as_one_only_when_they_are_one_tool(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any],
    second: dict[str, Any],
    same: bool,
) -> None:
    """A task moves between the rows of one tool with its agent's department."""
    monkeypatch.setattr(get_settings(), "capas_path", str(Path(__file__).parents[3] / "capas"))
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        a, b = await call.connection(**first), await call.connection(**second)
        await call.ran(a, "done")
        told = await call.told(b)
        assert (told is not None) is same
        # The rows may hold different logins, so nobody claims it ran here.
        assert told is None or SYSTEM_UNKNOWN in told


async def test_the_version_before_still_records_beside_this_one(
    app_session: AppSessionFactory,
) -> None:
    """A process still running during an update writes with the four columns it
    knows, and must find that a call ran wherever it did."""
    async with app_session(uuid.uuid4()) as db:
        call = await _systems(db)
        a, b = await call.connection(), await call.connection()
        await call.ran(a, "on a")
        await call.ran(b, "on b")
        row = m.ToolInvocation
        key = {k: v for k, v in call.call.items() if k != "arguments"}
        args_hash = args_fingerprint(call.call["arguments"])
        statement = insert(row).values(id=uuid.uuid4(), **key, args_hash=args_hash, result="old")
        await db.execute(
            statement.on_conflict_do_nothing(
                index_elements=["tenant_id", "task_id", "tool", "args_hash"]
            )
        )
        found = list(await db.scalars(select(row.result).where(row.args_hash == args_hash)))
        assert found == ["on a"]
