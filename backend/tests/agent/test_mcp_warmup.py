"""A run leg's first step warms its MCP sessions in the background, so the
bridge handshake overlaps the first model turn instead of the first tool
call (oc8.agent.mcp_warmup, spec D3).

The real pool, the bridge faked at the class every caller constructs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from tests.agents.test_mcp_pool_warm import _Bridge, bridge_pool  # noqa: F401 -- a fixture
from tests.api.test_internal_agent_mcp_pool import (
    _key_of,
    _per_member_world,
    _seed_mcp_run,
    odoo_plugin,  # noqa: F401 -- a fixture
)
from tests.api.test_internal_agent_tools_batch import _post_tools
from tests.data_rights.rights import NOBODY_ASKED

from oc8.agent import mcp_warmup

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pool(bridge_pool: Any) -> Any:  # noqa: F811 -- the imported fixture
    return bridge_pool


_WRITE_SCOPES = {"read": ["search_records"], "write": ["create_record"]}


async def _two_systems(app_session: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, list[Any]]:
    """A run pinned to three legacy connections, two of them granted by the
    department's frame and one switched off. Returns (tenant, agent id, run
    id, the three connections: odoo, crm, then the switched-off one)."""
    from oc8 import models as m

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        rw = {"enabled": True, "read": True, "modify": True}
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": dict(rw), "crm": dict(rw), "mail": {"enabled": False}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conns = [
            m.McpConnection(
                tenant_id=tenant,
                department_id=dept.id,
                name=name,
                transport="stdio",
                server_url=f"stdio://{name}",
                connected=True,
                config={"command": "x", "args": [name], "env": {"API_KEY": f"SECRET-{name}"}},
                scopes=dict(_WRITE_SCOPES),
            )
            for name in ("odoo", "crm", "mail")
        ]
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Angebot",
            state="in_progress",
        )
        db.add_all([*conns, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={**NOBODY_ASKED, "task": "x", "mcp_connection_ids": [str(c.id) for c in conns]},
        )
        db.add(run)
        await db.flush()
    return tenant, agent.id, run.id, conns


async def test_warm_up_opens_one_session_per_usable_connection(
    app_session: object, pool: Any
) -> None:
    tenant, _agent_id, run_id, (odoo, crm, mail) = await _two_systems(app_session)

    assert await mcp_warmup.warm_run(tenant, run_id) == 2
    assert _Bridge.opened == 2
    assert pool.live_count(odoo.id) == 1 and pool.live_count(crm.id) == 1
    assert pool.live_count(mail.id) == 0, "a connection the frame switched off is never warmed"


async def test_warm_up_skips_a_key_that_is_already_live(app_session: object, pool: Any) -> None:
    tenant, _agent_id, run_id, _conns = await _two_systems(app_session)

    await mcp_warmup.warm_run(tenant, run_id)
    assert await mcp_warmup.warm_run(tenant, run_id) == 0
    assert _Bridge.opened == 2


async def test_warm_up_opens_the_session_a_call_then_reuses(app_session: object, pool: Any) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant)

    assert await mcp_warmup.warm_run(tenant, run_id) == 1
    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {"model": "x"}}],
    )

    assert code == 200, body
    assert _Bridge.opened == 1, "the call opened a session of its own"
    [session] = _Bridge.sessions
    assert [c[0] for c in session.calls] == ["search_records"]
    assert pool.live_count(conn_id) == 1


async def test_warm_up_uses_the_pool_key_of_a_real_call(
    app_session: object, pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warm-up builds its launch through `pool_launch`, as /tools does:
    one key for one run and connection."""
    seen: dict[str, tuple[uuid.UUID, dict[str, Any]]] = {}
    real_warm, real_call = pool.warm, pool.call

    async def spy_warm(connection_id: uuid.UUID, **kwargs: Any) -> bool:
        seen["warm"] = (connection_id, kwargs)
        return await real_warm(connection_id, **kwargs)

    async def spy_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        seen["call"] = (connection_id, kwargs)
        return await real_call(connection_id, **kwargs)

    monkeypatch.setattr(pool, "warm", spy_warm)
    monkeypatch.setattr(pool, "call", spy_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant, http=True)

    await mcp_warmup.warm_run(tenant, run_id)
    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {"model": "x"}}],
    )
    assert code == 200, body

    assert set(seen) == {"warm", "call"}
    (warm_conn, warm_kwargs), (call_conn, call_kwargs) = seen["warm"], seen["call"]
    assert warm_conn == call_conn == conn_id
    assert _key_of(conn_id, warm_kwargs) == _key_of(conn_id, call_kwargs)
    assert warm_kwargs["identity"] == call_kwargs["identity"]
    assert warm_kwargs["tenant_id"] == call_kwargs["tenant_id"] == tenant
    assert _Bridge.opened == 1


@pytest.mark.usefixtures("odoo_plugin")
async def test_warm_up_never_warms_another_persons_login(app_session: object, pool: Any) -> None:
    """The run acts for Anna with her own login: the one session warmed acts
    for her, and only for her."""
    tenant, _agent, conn, anna, _own, run_id = await _per_member_world(app_session)

    assert await mcp_warmup.warm_run(tenant, run_id) == 1
    assert {k.identity.on_behalf_of for k in pool._LANES} == {anna}
    assert pool.live_count(conn.id) == 1


@pytest.mark.usefixtures("odoo_plugin")
async def test_a_revoked_access_warms_nothing(app_session: object, pool: Any) -> None:
    """The access decision runs for the warm-up as for a call: the agent's
    access row that lent Anna's login is gone, so nothing is opened."""
    from sqlalchemy import delete

    from oc8 import models as m

    tenant, agent, conn, _anna, _own, run_id = await _per_member_world(app_session)
    async with app_session(tenant) as db:  # type: ignore[operator]
        await db.execute(delete(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent.id))

    assert await mcp_warmup.warm_run(tenant, run_id) == 0
    assert _Bridge.opened == 0
    assert pool.live_count(conn.id) == 0


async def test_a_failed_warm_up_is_logged_only(
    app_session: object, pool: Any, caplog: pytest.LogCaptureFixture
) -> None:
    tenant, _agent_id, run_id, (odoo, crm, _mail) = await _two_systems(app_session)
    _Bridge.fail = True

    with caplog.at_level(logging.DEBUG, logger="oc8.agent.mcp_warmup"):
        assert await mcp_warmup.warm_run(tenant, run_id) == 0

    assert "warm-up" in caplog.text
    assert "odoo" in caplog.text and "RuntimeError" in caplog.text
    assert "SECRET" not in caplog.text, "the environment leaked into the log"
    warm_records = [r for r in caplog.records if r.name == "oc8.agent.mcp_warmup"]
    assert warm_records and all(r.levelno == logging.INFO for r in warm_records)
    assert all(r.exc_info is None for r in warm_records)
    assert pool.live_count(odoo.id) == 0 and pool.live_count(crm.id) == 0


async def test_a_failed_warm_up_teaches_the_adaptive_limit_nothing(
    app_session: object, pool: Any
) -> None:
    """A warm-up that fails is no throttle: the family's limit is neither
    lowered nor held back by a Retry-After."""
    tenant, _agent_id, run_id, _conns = await _two_systems(app_session)
    _Bridge.fail = True

    await mcp_warmup.warm_run(tenant, run_id)

    initial = pool._limits().limit_initial
    for limit in pool._FAMILIES.values():
        assert limit.value == initial
        assert limit.blocked_for() == 0


async def test_warm_up_writes_nothing_to_the_run(app_session: object, pool: Any) -> None:
    from oc8 import models as m

    tenant, _agent_id, run_id, _conns = await _two_systems(app_session)
    async with app_session(tenant) as db:  # type: ignore[operator]
        before = dict((await db.get(m.AgentRun, run_id)).context)
        audits_before = (await db.execute(select(func.count()).select_from(m.AuditEvent))).scalar()

    assert await mcp_warmup.warm_run(tenant, run_id) == 2

    async with app_session(tenant) as db:  # type: ignore[operator]
        assert (await db.get(m.AgentRun, run_id)).context == before
        audits_after = (await db.execute(select(func.count()).select_from(m.AuditEvent))).scalar()
    assert audits_after == audits_before


async def test_warm_up_binds_no_run_files(
    app_session: object, pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started from a request that has the run's files bound, the warm-up
    runs in a context of its own: neither it nor the session it opens holds
    any run's files (Review Focus 4)."""
    from oc8.agent.run_files import RunFiles, bind_run_files, current_run_files

    seen: list[Any] = []
    real_warm = pool.warm

    async def spy_warm(connection_id: uuid.UUID, **kwargs: Any) -> bool:
        seen.append(current_run_files())
        return await real_warm(connection_id, **kwargs)

    monkeypatch.setattr(pool, "warm", spy_warm)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    with bind_run_files(RunFiles(tenant_id=tenant, run_id=run_id, agent_id=agent_id)):
        task = mcp_warmup.start_warm_up(tenant, run_id)
    assert await task == 1

    assert seen == [None]
    assert _Bridge.files_seen == [None]


async def test_start_warm_up_holds_its_task_until_done(app_session: object, pool: Any) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
    _Bridge.gate = asyncio.Event()
    _Bridge.entered = asyncio.Event()

    task = mcp_warmup.start_warm_up(tenant, run_id)
    await asyncio.wait_for(_Bridge.entered.wait(), timeout=5)
    assert task in mcp_warmup._TASKS
    _Bridge.gate.set()
    assert await task == 1
    await asyncio.sleep(0)
    assert task not in mcp_warmup._TASKS


async def test_a_warm_up_of_a_missing_run_opens_nothing(app_session: object, pool: Any) -> None:
    assert await mcp_warmup.warm_run(uuid.uuid4(), uuid.uuid4()) == 0
    assert _Bridge.opened == 0


@pytest.mark.usefixtures("odoo_plugin")
async def test_warm_up_leaves_a_stale_prompt_and_notice_on_the_run(
    app_session: object, pool: Any
) -> None:
    """The warm-up resolves with no tool (the read right). A connect prompt
    raised because a write needs more, and the connection's tool notice,
    stay as they are: the warm-up writes nothing to the run, so it never
    hides a prompt nor holds the run row's lock while it resolves."""
    from oc8 import models as m

    tenant, _agent, conn, _anna, _own, run_id = await _per_member_world(app_session)
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        run.context = {
            **run.context,
            "connection_required": {"integration": "odoo_mcp", "reason": "needs_reauth"},
            "tool_notices": [{"tool": conn.name, "reason": "incomplete"}],
        }
    async with app_session(tenant) as db:  # type: ignore[operator]
        before = dict((await db.get(m.AgentRun, run_id)).context)

    assert await mcp_warmup.warm_run(tenant, run_id) == 1

    async with app_session(tenant) as db:  # type: ignore[operator]
        assert (await db.get(m.AgentRun, run_id)).context == before


async def test_app_shutdown_cancels_and_awaits_running_warm_ups(
    app_session: object, pool: Any
) -> None:
    """A warm-up still opening when the app stops is cancelled and awaited:
    no warm-up task outlives the app's loop."""
    from asgi_lifespan import LifespanManager

    from oc8.main import create_app

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
    _Bridge.gate = asyncio.Event()
    _Bridge.entered = asyncio.Event()

    async with LifespanManager(create_app()):
        task = mcp_warmup.start_warm_up(tenant, run_id)
        await asyncio.wait_for(_Bridge.entered.wait(), timeout=5)

    assert task.done()
    assert not mcp_warmup._TASKS
