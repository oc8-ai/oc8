"""A resource of a system disconnected while the run works is not read: core
tools that reach a system themselves are refused as its own tools are."""

from __future__ import annotations

import base64
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter import ToolCall
from tests.agent.test_engine_direct_access import (
    _copilot,
    _patch,
    _RecordingServer,
    _run,
    _stub_read_resource,
    _turn,
)
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers, install
from tests.copilot.direct_access_helpers import READ_WRITE, chat_run, direct_office, grant
from tests.data_rights.rights import release_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

_SEARCH: dict[str, Any] = {"model": "res.partner", "fields": ["name"]}
_RECORD = {"connection": "odoo", "uri": "odoo://res.partner/record/1"}


@pytest.mark.parametrize("lost", ["", "disconnected", "deleted"])
async def test_oscar_reads_no_resource_of_a_system_disconnected_since(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """The grant outlives the disconnect, since a login still leads there."""
    monkeypatch.setattr(get_settings(), "secret_kek", base64.b64encode(bytes(32)).decode())

    async def no_env(*_a: Any, **_kw: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr("oc8.connections.runtime_env.resolve_mcp_env", no_env)
    tenant = uuid.uuid4()
    async with api() as c:
        await install(c, headers(tenant, "boss", "org_admin"), "odoo_mcp")
    await credential_row(app_session, tenant, owner=None)
    reads = _stub_read_resource(monkeypatch)
    async with app_session(tenant) as db:

        class Losing(_RecordingServer):
            async def call(self, name: str, arguments: dict[str, Any]) -> str:
                answer = await super().call(name, arguments)
                row = await db.scalar(select(m.McpConnection).where(m.McpConnection.name == "odoo"))
                assert row is not None
                if lost == "disconnected":
                    row.connected = False
                elif lost:
                    await db.delete(row)
                await db.flush()
                return answer

        _patch(
            monkeypatch,
            Losing(delay_s=0),
            [
                _turn("", ToolCall(id="c1", name="search_records", arguments=_SEARCH)),
                _turn("", ToolCall(id="c2", name="read_resource", arguments=_RECORD)),
                _turn("done"),
            ],
        )
        office = await direct_office(db, tenant)
        dept = await db.get_one(m.Department, office.department_id)
        dept.frame = {"tools": {"odoo": dict(READ_WRITE)}}
        row = await db.scalar(select(m.McpConnection).where(m.McpConnection.name == "odoo"))
        assert row is not None
        row.connected = True
        agent = await _copilot(db, office)
        await release_agent(db, agent, dept.id, "odoo")
        await grant(db, office, tool_key="odoo")
        await _run(db, office, agent, await chat_run(db, office))
    assert [read["uri"] for read in reads] == ([] if lost else [_RECORD["uri"]])
