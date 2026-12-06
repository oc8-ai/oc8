"""The teams capa end to end through core's webhook: a Bot Framework activity
signed with (fake) Bot Framework keys, posted to
`/api/v1/events/teams/webhook/{tenant}`, is routed by the token's audience to
the organisation's Teams bot login, verified and parsed by the capa loaded
from disk, and starts the agent whose trigger watches the channel -- once.

The capa is not imported here: core finds and loads it like any capa."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import jwt
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import select

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.events import webhooks
from oc8.net import signed_bearer
from oc8.runtime.queue import RunQueue
from oc8.secrets.service import store_secret
from oc8.triggers.service import create_trigger
from tests.conftest import AppSessionFactory
from tests.events.polled import agent, organisation, use_kek

pytestmark = pytest.mark.asyncio

CAPA = "teams"
EVENT_TYPE = "teams.message_received"
APP_ID = "11111111-2222-3333-4444-555555555555"
TENANT_AAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "s3cr3t~client~secret"
SERVICE_URL = "https://smba.trafficmanager.net/teams/"
CHANNEL = "19:support@thread.tacv2"
CAPAS_ROOT = Path(__file__).resolve().parents[3] / "capas"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


@pytest.fixture(autouse=True)
def _bot_framework_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    jwk: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
    jwk.update(kid="k1", use="sig", alg="RS256")

    async def fake_fetch(url: str, *, timeout_s: float) -> dict[str, Any]:
        assert url == "https://login.botframework.com/v1/.well-known/keys"
        return {"keys": [jwk]}

    signed_bearer.clear_key_cache()
    monkeypatch.setattr(signed_bearer, "_fetch_json", fake_fetch)
    yield
    signed_bearer.clear_key_cache()


@pytest.fixture(autouse=True)
def _capas_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core finds the capa where the repository keeps it."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "capas_path", str(CAPAS_ROOT))


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    saved = dict(webhooks._SOURCES)
    yield
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(saved)


async def _install(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    discovered = find_plugin(CAPA)
    assert discovered is not None and discovered.manifest is not None
    async with app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name=CAPA, type="tool_pack")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=tenant,
            capa_id=capa.id,
            semver=str(discovered.manifest["version"]),
            manifest=discovered.manifest,
            artifact_hash=b"x",
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        db.add(
            m.CapaInstallation(
                tenant_id=tenant, capa_id=capa.id, version_id=version.id, status="enabled"
            )
        )


async def _bot_login(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    async with app_session(tenant) as db:
        cred = m.Credential(
            tenant_id=tenant,
            name="Teams bot",
            credential_type="teams_agent_bot",
            field_values={"app_id": APP_ID, "tenant_id": TENANT_AAD},
            secret_refs={},
        )
        db.add(cred)
        await db.flush()
        ref = f"credential/{cred.id}/app_password"
        await store_secret(db, tenant_id=tenant, name=ref, value=SECRET, kind="credential")
        cred.secret_refs = {"app_password": ref}
        return cred.id


def _signed(activity: dict[str, Any], *, audience: str = APP_ID) -> dict[str, str]:
    now = int(time.time())
    token = jwt.encode(
        {
            "aud": audience,
            "iss": "https://api.botframework.com",
            "iat": now,
            "exp": now + 600,
            "serviceUrl": activity["serviceUrl"],
        },
        KEY,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    return {
        "authorization": f"Bearer {token}",
        "content-type": "application/json",
    }


def _mention(message_id: str, text: str = "<at>Helper</at> where is my order?") -> dict[str, Any]:
    return {
        "type": "message",
        "id": message_id,
        "serviceUrl": SERVICE_URL,
        "channelId": "msteams",
        "from": {"id": "29:1ann", "name": "Ann", "aadObjectId": str(uuid.uuid4())},
        "recipient": {"id": f"28:{APP_ID}", "name": "Helper"},
        "conversation": {
            "id": f"{CHANNEL};messageid={message_id}",
            "conversationType": "channel",
            "tenantId": TENANT_AAD,
        },
        "text": text,
        "entities": [
            {
                "type": "mention",
                "text": "<at>Helper</at>",
                "mentioned": {"id": f"28:{APP_ID}", "name": "Helper"},
            }
        ],
        "channelData": {
            "tenant": {"id": TENANT_AAD},
            "team": {"id": "19:team@thread.tacv2", "name": "Support team"},
            "channel": {"id": CHANNEL, "name": "Support"},
        },
    }


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _runs(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.tenant_id == tenant)
                    .order_by(m.AgentRun.created_at)
                )
            )
            .scalars()
            .all()
        )


async def test_a_signed_mention_starts_one_run_and_a_forgery_starts_none(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    await _install(app_session, tenant)
    credential_id = await _bot_login(app_session, tenant)
    agent_id = await agent(app_session, tenant, tool_key=CAPA, credential_id=credential_id)
    async with app_session(tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="event",
            task_text="Answer it",
            event_source=CAPA,
            event_type=EVENT_TYPE,
            event_target_credential_id=credential_id,
            event_config={"channels": [CHANNEL], "only_mentions": True},
        )
        trigger_id = trigger.id
    url = f"/api/v1/events/{CAPA}/webhook/{tenant}"
    activity = _mention("1700000000123")
    raw = json.dumps(activity).encode()

    async with _http() as http:
        forged = await http.post(
            url, content=raw, headers=_signed(activity, audience=str(uuid.uuid4()))
        )
        tampered = dict(activity, serviceUrl="https://evil.example.com/")
        evil = await http.post(
            url, content=json.dumps(tampered).encode(), headers=_signed(tampered)
        )
        first = await http.post(url, content=raw, headers=_signed(activity))
        again = await http.post(url, content=raw, headers=_signed(activity))
        plain = _mention("1700000000999", text="no mention here")
        plain["entities"] = []
        unmentioned = await http.post(
            url, content=json.dumps(plain).encode(), headers=_signed(plain)
        )

    assert forged.status_code == 401
    assert evil.status_code == 401
    assert (first.status_code, again.status_code, unmentioned.status_code) == (200, 200, 200)
    (run,) = await _runs(app_session, tenant)
    assert run.agent_id == agent_id
    assert run.context["trigger_id"] == str(trigger_id)
    payload = run.context["event_payload"]
    assert payload["text"] == "where is my order?"
    assert payload["conversation_id"] == f"{CHANNEL};messageid=1700000000123"
    assert "teams_reply" in str(run.context["task"])
    assert SECRET not in json.dumps(run.context, default=str)


async def test_a_bot_already_kept_for_approvals_is_refused_as_a_teams_tools_bot(
    app_session: AppSessionFactory,
) -> None:
    """One Azure Bot per capa: core tells the validator whose login it
    checks, and the Teams validator refuses an app id the organisation
    already uses for Teams approvals -- before calling Microsoft."""
    from oc8.credentials.errors import CredentialCheckFailed
    from oc8.credentials.service import check_credential_values

    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    await _install(app_session, tenant)
    async with app_session(tenant) as db:
        db.add(
            m.Credential(
                tenant_id=tenant,
                name="Approvals bot",
                credential_type="teams_bot",
                field_values={"app_id": APP_ID.upper()},
                secret_refs={},
            )
        )
    values = {"app_id": APP_ID, "app_password": SECRET, "tenant_id": TENANT_AAD}
    async with app_session(tenant) as db:
        with pytest.raises(CredentialCheckFailed) as caught:
            await check_credential_values(
                db, tenant_id=tenant, credential_type="teams_agent_bot", field_values=values
            )
    assert "Teams approvals" in str(caught.value.detail or caught.value)
