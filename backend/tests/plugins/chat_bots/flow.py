"""Shared set-up for the chat bot capas' core-side tests: the real capa
installed off disk, a bot login stored as production stores it, an agent
fixed to it, and the capa's HTTP client answered by a fake (no test reaches
the network)."""

from __future__ import annotations

import base64
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import load_plugin
from oc8.config import get_settings
from oc8.credentials.service import create_credential
from tests.conftest import AppSessionFactory

# tests/plugins/chat_bots/<this> -> tests -> backend -> repo root.
CAPAS_DIR = Path(__file__).resolve().parents[4] / "capas"


def real_capas_dir_with_kek(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(CAPAS_DIR))
    get_settings.cache_clear()
    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


def headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


def fake_api(
    monkeypatch: pytest.MonkeyPatch, capa: str, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    """Answer the capa's HTTP client -- the copy core loaded by path -- with
    `handler`; returns the requests it saw."""
    discovered = find_plugin(capa, [str(CAPAS_DIR)])
    assert discovered is not None and load_plugin(discovered)
    module = sys.modules[f"oc8_capa_{capa}_api"]
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(module, "transport", httpx.MockTransport(answer))
    return seen


async def organisation(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    """The poll tick only visits organisations that exist and may run."""
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant, slug=f"t-{tenant.hex[:12]}", name="Org", tier="standard", region="eu"
            )
        )


async def install(client: AsyncClient, tenant: uuid.UUID, capa: str) -> None:
    r = await client.post(
        "/api/v1/capas/install-from-disk", json={"pluginId": capa}, headers=headers(tenant)
    )
    assert r.status_code == 201, r.text
    r = await client.post(
        f"/api/v1/capas/{r.json()['pluginId']}/enable",
        json={"grantedPermissions": ["mcp:connect", "secrets:use"]},
        headers=headers(tenant),
    )
    assert r.status_code == 200, r.text


async def bot_login(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    credential_type: str,
    name: str,
    token: str,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=tenant,
            name=name,
            credential_type=credential_type,
            field_values={"token": token},
        )
        return cred.id


async def agent_fixed_to(
    app_session: AppSessionFactory, tenant: uuid.UUID, logins: dict[str, uuid.UUID]
) -> uuid.UUID:
    """An agent fixed to one login per tool key."""
    async with app_session(tenant) as db:
        row = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="Community bot")
        db.add(row)
        await db.flush()
        for tool_key, credential_id in logins.items():
            db.add(
                m.AgentToolAccess(
                    tenant_id=tenant,
                    agent_id=row.id,
                    tool_key=tool_key,
                    mode="fixed",
                    credential_id=credential_id,
                )
            )
        return row.id


async def create_trigger(
    client: AsyncClient, tenant: uuid.UUID, agent_id: uuid.UUID, capa: str, **body: Any
) -> Any:
    return await client.post(
        f"/api/v1/agents/{agent_id}/triggers",
        json={
            "kind": "event",
            "taskText": "Answer it.",
            "eventSource": capa,
            "eventType": f"{capa}.message_received",
            **body,
        },
        headers=headers(tenant),
    )


async def make_due(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    """Every polled trigger due again; fails on a poll that went wrong."""
    async with app_session(tenant) as db:
        for row in (await db.execute(select(m.EventSourceCursor))).scalars():
            assert row.last_error is None, row.last_error
            row.next_poll_at = None


async def runs(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.agent_id == agent_id)
                    .order_by(m.AgentRun.created_at)
                )
            )
            .scalars()
            .all()
        )
