"""A person with a login of their own to a connected system no core code knows: the
fixture of the own-login rule. The system is a capa written for the test."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.engine import ReadOnlyBridge, open_run_task
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.config import get_settings
from oc8.connections.runtime_env import run_mcp_env
from oc8.data_rights.decide import SessionLogin, open_login
from tests.agent.test_engine_direct_access import TOOLS, _SpyBus, _Stream
from tests.agent.test_engine_parallel_reads import _RecordingServer, _StubSession
from tests.copilot.direct_access_helpers import DirectOffice

KEY = "zz_unknown"
TYPE = "zz_unknown_login"

_PLUGIN = f"""
[plugin]
name = "{KEY}"
label = "Zz Unknown"
version = "1.0.0"
type = "tool_pack"
trust = "first_party"
summary = "A system no core code knows"
permissions = ["mcp:connect", "secrets:use"]
"""

_TOOL_PACK = f"""
[[connections]]
key = "primary"
name = "{KEY}"
transport = "stdio"
server_url = ""
credential_type = "{TYPE}"

[connections.scopes]
read = ["search_records"]
modify = ["update_record"]

[connections.credential_env_fields]
LOGIN_URL = "url"

[connections.config]
command = "python"
args = ["-m", "bridge"]
"""

_TYPE = f"""
name = "{TYPE}"
display_name = "Zz Unknown login"

[[fields]]
key = "url"
label = "URL"
kind = "url"
"""


def ship(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The capa on disk, beside the real ones."""
    pack = root / "made" / KEY
    (pack / "credential_types").mkdir(parents=True)
    (pack / "plugin.toml").write_text(_PLUGIN)
    (pack / "tool_pack.toml").write_text(_TOOL_PACK)
    (pack / "credential_types" / f"{TYPE}.toml").write_text(_TYPE)
    real = Path(__file__).resolve().parents[3] / "capas"
    monkeypatch.setenv("OC8_CAPAS_PATH", f"{root / 'made'},{real}")
    get_settings.cache_clear()
    invalidate_discovery_cache()


async def _enabled(db: AsyncSession, tenant: uuid.UUID) -> None:
    found = find_plugin(KEY)
    assert found is not None and found.valid and found.manifest is not None, found
    capa = m.Capa(tenant_id=tenant, name=KEY, type="tool_pack")
    db.add(capa)
    await db.flush()
    version = m.CapaVersion(
        tenant_id=tenant,
        capa_id=capa.id,
        semver="1.0.0",
        manifest=found.manifest,
        artifact_hash=b"zz",
        permissions=[],
    )
    db.add(version)
    await db.flush()
    capa.current_version_id = version.id
    db.add(m.CapaInstallation(tenant_id=tenant, capa_id=capa.id, status="enabled"))
    await db.flush()


async def person(db: AsyncSession, tenant: uuid.UUID, subject: str) -> m.OrgMember:
    row = m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4(), display_name=subject.title()
    )
    db.add(row)
    await db.flush()
    return row


async def login(
    db: AsyncSession, tenant: uuid.UUID, owner: uuid.UUID | None, *, url: str = "https://zz.test"
) -> m.Credential:
    row = m.Credential(
        tenant_id=tenant,
        name=f"Zz {uuid.uuid4().hex[:6]}",
        credential_type=TYPE,
        field_values={"url": url},
        secret_refs={},
        owner_member_id=owner,
    )
    db.add(row)
    await db.flush()
    return row


async def seat(
    db: AsyncSession,
    office: DirectOffice,
    policy: dict[str, Any] | None,
    *,
    seat_role: str = "dept_viewer",
) -> m.Department:
    """A department of the person's, which says `policy` about the system."""
    department = m.Department(
        tenant_id=office.tenant,
        name=f"Team {uuid.uuid4().hex[:6]}",
        frame={"tools": {KEY: policy} if policy is not None else {}},
    )
    db.add(department)
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=office.tenant,
            member_id=office.member_id,
            department_id=department.id,
            seat_role=seat_role,
        )
    )
    await db.flush()
    return department


async def own_office(db: AsyncSession, tenant: uuid.UUID, *, own: bool = True) -> DirectOffice:
    """Anna, in no department, with her Oscar conversation and a login of her own."""
    db.add(
        m.Organization(
            id=tenant,
            slug=f"t{tenant.hex[:10]}",
            name="T",
            tier="standard",
            region="eu",
            settings={},
        )
    )
    await db.flush()
    copilot = await get_or_create_assistant(db, tenant_id=tenant)
    await _enabled(db, tenant)
    anna = await person(db, tenant, "anna")
    if own:
        await login(db, tenant, anna.id)
    session = m.ChatSession(tenant_id=tenant, agent_id=copilot.id, member_id=anna.id)
    db.add(session)
    await db.flush()
    task = await open_run_task(db, agent=copilot, task_text="chat", tenant_id=tenant)
    session.task_id = task.id
    await db.flush()
    assert copilot.department_id is not None
    return DirectOffice(
        tenant=tenant,
        copilot_id=copilot.id,
        department_id=copilot.department_id,
        member_id=anna.id,
        subject="anna",
        session_id=session.id,
        task_id=task.id,
        connection_id=uuid.uuid4(),  # there is no row until a call makes one
    )


async def block(db: AsyncSession, tenant: uuid.UUID, *keys: str) -> None:
    from oc8.connections.blocked import set_blocked_systems

    await set_blocked_systems(db, tenant_id=tenant, tool_keys=keys)


class Opened(list[tuple[str, uuid.UUID | None, str]]):
    """(system, the login the session was started with, the right it was lent for)"""


def bridges(
    monkeypatch: pytest.MonkeyPatch, recorder: _RecordingServer, script: list[Any]
) -> tuple[Opened, _SpyBus, _Stream]:
    """As `test_engine_direct_access._patch`, with the login the app itself chooses."""
    opened = Opened()

    async def _open(
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        mcp_conn: m.McpConnection,
        run: m.AgentRun,
        record: bool = True,
        logins: dict[uuid.UUID, SessionLogin] | None = None,
    ) -> Any:
        launch = await run_mcp_env(db, run=run, conn=mcp_conn, tool="*", record=record)
        if logins is not None:
            logins[mcp_conn.id] = await open_login(db, mcp_conn, launch.identity.login)
        opened.append((mcp_conn.name, launch.identity.login, launch.right))
        session = _StubSession(recorder, TOOLS)
        return ReadOnlyBridge(session, mcp_conn) if launch.right == "read" else session

    bus, stream = _SpyBus(), _Stream(script)
    monkeypatch.setattr("oc8.agent.engine._open_mcp_session", _open)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: bus)
    return opened, bus, stream
