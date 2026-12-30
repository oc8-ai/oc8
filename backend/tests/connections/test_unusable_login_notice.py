"""A system whose chosen login is gone or a person's own does not vanish from a
run without a word: like an incomplete login it is a configuration notice, for
a server added by hand as for a shipped tool, whatever runtime the run has."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.offering import connection_notes
from oc8.api.mcp_gateway import _initialize_result
from oc8.api.v1.internal_agent import _discover_connection_tools
from oc8.api.v1.run import run_to_dto
from oc8.connections.access import ConnectionRequired
from oc8.connections.blocked import BLOCKED_SYSTEMS_SETTING
from oc8.connections.runtime_env import listing_notice, run_mcp_env
from oc8.credentials.service import delete_credential
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, install
from tests.connections.test_login_of_department import (
    MODES,
    OPEN,
    SCOPES,
    World,
    _admin,
    _conn,
    _only,
    _run,
    _servers,  # noqa: F401  (the servers of these tests)
    _store,
    _world,
)
from tests.data_rights.rights import NOBODY_ASKED

pytestmark = pytest.mark.asyncio

KINDS = ("by_hand", "shipped", "chosen")
#: tool key, integration, label.
NAMED = {
    "by_hand": ("billing", "billing", "billing"),
    "shipped": ("odoo", "odoo_mcp", "Odoo"),
    "chosen": ("odoo", "odoo_mcp", "Odoo"),
}


async def _chosen(
    app_session: AppSessionFactory, w: World, kind: str, *, other: bool = True
) -> uuid.UUID:
    """The agent is set to a row whose login is gone, and to a system that works.
    `chosen`: the row names no login, the agent's own choice was deleted."""
    key = NAMED[kind][0]
    await _only(app_session, w, "login_gone", "other_system")
    row_id = w.rows["login_gone"]
    if kind != "by_hand":
        async with api() as c:
            await install(c, _admin(w), "odoo_mcp")
        async with app_session(w.tenant) as db:
            gone = await db.get_one(m.McpConnection, row_id)
            mark = {"_plugin_name": "odoo_mcp", "_connection_key": "primary"}
            pinned = gone.credential_id if kind == "shipped" else None
            row = _conn(w.tenant, "gone", None, name=key, credential_id=pinned, config=mark)
            db.add(row)
            await db.flush()
            row_id = row.id
    if kind == "chosen":
        async with app_session(w.tenant) as db:
            login = m.Credential(tenant_id=w.tenant, name="Chosen", credential_type="odoo_login")
            db.add(login)
            await db.flush()
            db.add(
                m.AgentToolAccess(
                    tenant_id=w.tenant,
                    agent_id=w.agent,
                    tool_key=key,
                    mode="fixed",
                    credential_id=login.id,
                    set_with_manage=True,
                )
            )
            await db.flush()
            await delete_credential(db, tenant_id=w.tenant, credential_id=login.id, force=True)
    tools: dict[str, Any] = {key: {**OPEN, "connection_id": str(row_id)}}
    if other:
        tools["crm"] = {**OPEN, "connection_id": str(w.rows["other_system"])}
    await _store(app_session, w, {"tools": tools})
    return row_id


def _notice(kind: str) -> dict[str, Any]:
    tool, integration, label = NAMED[kind]
    return {
        "tool": tool,
        "integration": integration,
        "label": label,
        "reason": "login_unusable",
        "missing": [],
    }


def _words(kind: str) -> str:
    return (
        f"connection_required: the login chosen for {NAMED[kind][2]} is gone or a person's own, "
        "so it is not used. An administrator can choose another one for this agent."
    )


async def _context(app_session: AppSessionFactory, w: World) -> dict[str, Any]:
    async with app_session(w.tenant) as db:
        run = await db.scalar(select(m.AgentRun).order_by(m.AgentRun.created_at.desc()).limit(1))
        assert run is not None
        return dict(run.context)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_run_that_has_other_systems_says_it_quietly(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = await _world(app_session)
    await _chosen(app_session, w, kind)
    used, _said = await _run(app_session, monkeypatch, w, "engine")
    assert used == ["other_system"]
    context = await _context(app_session, w)
    assert context["tool_notices"] == [_notice(kind)]
    assert not context.get("connection_required")


@pytest.mark.parametrize("kind", KINDS)
async def test_a_run_with_nothing_else_says_it_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = await _world(app_session)
    await _chosen(app_session, w, kind, other=False)
    used, _said = await _run(app_session, monkeypatch, w, "engine")
    assert used == []
    context = await _context(app_session, w)
    assert context["connection_required"]["reason"] == "login_unusable"
    assert context["connection_required"]["label"] == NAMED[kind][2]
    assert not context.get("tool_notices")


@pytest.mark.parametrize("kind", KINDS)
async def test_a_call_that_reaches_for_it_is_refused_and_says_why(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = await _world(app_session)
    row_id = await _chosen(app_session, w, kind)
    # From outside this process: the server is not started either.
    for mode in MODES[1:]:
        used, _said = await _run(app_session, monkeypatch, w, mode)
        assert "login_gone" not in used and "gone" not in used
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent,
            state="done",
            source="cron",
            context={**NOBODY_ASKED, "task": "x"},
        )
        db.add(run)
        await db.flush()
        row = await db.get_one(m.McpConnection, row_id)
        with pytest.raises(ConnectionRequired) as refused:
            await run_mcp_env(db, run=run, conn=row, tool="list_things")
        assert str(refused.value) == _words(kind)
        assert run.context["connection_required"]["reason"] == "login_unusable"
        # One line for one system: the prompt, not the quiet notice beside it.
        other = {**_notice(kind), "tool": "crm", "integration": "crm", "label": "crm"}
        run.context = {**run.context, "tool_notices": [_notice(kind), other]}
        shown = run_to_dto(run)
        assert shown.connection_required is not None and shown.tool_notices == [other]
        run.context = {**run.context, "connection_required": None}
        assert run_to_dto(run).tool_notices == [_notice(kind), other]
        run.context = {**run.context, "connection_required": refused.value.as_context()}
        if kind == "by_hand":
            # It works again: the prompt is stale.
            row.credential_id = None
            await db.flush()
            await run_mcp_env(db, run=run, conn=row, tool="list_things")
            assert run.context["connection_required"] is None


@pytest.mark.parametrize("kind", KINDS)
async def test_the_runtimes_outside_this_process_name_it_when_they_list(
    app_session: AppSessionFactory,
    redis_url: str,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    w = await _world(app_session)
    row_id = await _chosen(app_session, w, kind)
    await mcp_pool.close_all()
    async with app_session(w.tenant) as db:
        agent, dept = await db.get_one(m.Agent, w.agent), await db.get_one(m.Department, w.b)
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent,
            state="running",
            source="cron",
            context={**NOBODY_ASKED, "task": "x"},
        )
        db.add(run)
        await db.flush()
        row = await db.get_one(m.McpConnection, row_id)
        conns = [row, await db.get_one(m.McpConnection, w.rows["other_system"])]
        result = await _initialize_result(db, run=run, agent=agent, dept=dept, conns=conns)
        assert result["instructions"] == _words(kind)
        assert run.context["tool_notices"] == [_notice(kind)]
        assert [r.getMessage() for r in caplog.records if "login_unusable" in r.getMessage()] == [
            f"connection {NAMED[kind][0]} is not offered to run {run.id}: login_unusable"
        ]
        schemas, _routes, unavailable, _res, _prompts = await _discover_connection_tools(
            db, run=run, agent=agent, dept=dept, conns=conns, pinned={"narrowing": agent.narrowing}
        )
        assert {s["name"] for s in schemas} == {*SCOPES["read"], *SCOPES["modify"]}
        assert unavailable == [
            {"name": NAMED[kind][0], "reason": _words(kind), "notice": _notice(kind)}
        ]
        assert connection_notes(unavailable) == [_words(kind)]
        assert "connection_required" not in run.context

        # Another login chosen: the line is gone with the next listing.
        if kind == "by_hand":
            row.credential_id = None
            await db.flush()
            await run_mcp_env(db, run=run, conn=row, listing=True)
            assert run.context["tool_notices"] == []


async def test_a_working_server_added_by_hand_says_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        agent, dept = await db.get_one(m.Agent, w.agent), await db.get_one(m.Department, w.b)
        for name in ("server_of_b", "login_of_b"):
            conn = await db.get_one(m.McpConnection, w.rows[name])
            agent.narrowing = {"tools": {"billing": {**OPEN, "connection_id": str(conn.id)}}}
            dept.frame = {"tools": {"billing": dict(OPEN)}}
            run = m.AgentRun(
                tenant_id=w.tenant,
                agent_id=w.agent,
                state="done",
                context={**NOBODY_ASKED, "task": "x"},
            )
            db.add(run)
            await db.flush()
            result = await _initialize_result(db, run=run, agent=agent, dept=dept, conns=[conn])
            assert "instructions" not in result and "tool_notices" not in run.context


async def _persons_and_blocked(
    db: AsyncSession, w: World, row_id: uuid.UUID, system: str
) -> m.McpConnection:
    """The row is set to Anna's login, and nobody's own may be used for the system."""
    db.add(
        m.Organization(
            id=w.tenant,
            name="Acme",
            slug=f"acme-{w.tenant.hex[:8]}",
            settings={BLOCKED_SYSTEMS_SETTING: [system]},
        )
    )
    row = await db.get_one(m.McpConnection, row_id)
    row.credential_id = await db.scalar(
        select(m.Credential.id).where(m.Credential.name == "annas_login")
    )
    await db.flush()
    return row


@pytest.mark.parametrize("listed_by", ["listing", "handshake"])
@pytest.mark.parametrize("kind", ["by_hand", "shipped"])
async def test_a_blocked_system_clears_the_older_line(
    app_session: AppSessionFactory, redis_url: str, kind: str, listed_by: str
) -> None:
    """Set to a person's login and blocked since: the run may not use it, and what an
    earlier leg said about it is no longer why."""
    w = await _world(app_session)
    row_id = await _chosen(app_session, w, kind)
    async with app_session(w.tenant) as db:
        row = await _persons_and_blocked(db, w, row_id, NAMED[kind][0])
        other = {**_notice(kind), "tool": "crm"}
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent,
            state="running",
            source="cron",
            context={**NOBODY_ASKED, "task": "x", "tool_notices": [_notice(kind), other]},
        )
        db.add(run)
        await db.flush()
        if listed_by == "handshake":
            assert await listing_notice(db, run=run, conn=row) is None
        else:
            with pytest.raises((ConnectionRequired, PermissionError)):
                await run_mcp_env(db, run=run, conn=row, listing=True)
        assert run.context["tool_notices"] == [other]


@pytest.mark.parametrize("kind", ["by_hand", "shipped"])
async def test_the_next_leg_of_a_blocked_system_clears_the_older_line(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = await _world(app_session)
    row_id = await _chosen(app_session, w, kind)
    async with app_session(w.tenant) as db:
        await _persons_and_blocked(db, w, row_id, NAMED[kind][0])
    used, _said = await _run(
        app_session, monkeypatch, w, "engine", context={"tool_notices": [_notice(kind)]}
    )
    assert used == ["other_system"]
    assert (await _context(app_session, w))["tool_notices"] == []
