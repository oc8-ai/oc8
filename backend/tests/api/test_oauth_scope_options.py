"""Opt-in permissions on a personal connect: a capa declares named scope
options for its provider (`oauth_provision.optional_scopes`), a person
switches one on when connecting, and only then are its scopes asked for."""

from __future__ import annotations

import base64
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.api.v1 import oauth as oauth_api
from oc8.auth import get_identity_provider
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import parse_manifest
from oc8.connections.integrations import InstalledIntegration, integration_from_manifest
from oc8.main import create_app
from oc8.oauth.providers import MICROSOFT_TOOL_SCOPES

pytestmark = pytest.mark.asyncio

_CAPAS_ROOT = Path(__file__).resolve().parents[3] / "capas"
TEAMS = {
    "Chat.ReadWrite",
    "ChannelMessage.Send",
    "ChannelMessage.Read.All",
    "Team.ReadBasic.All",
    "Channel.ReadBasic.All",
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    s = config.get_settings()
    monkeypatch.setattr(s, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False)
    monkeypatch.setattr(s, "microsoft_oauth_client_id", "plat-ms-id", raising=False)
    monkeypatch.setattr(s, "microsoft_oauth_client_secret", "plat-ms-sec", raising=False)
    monkeypatch.setattr(s, "oauth_redirect_base_url", "https://api.example.com", raising=False)


def _microsoft365(available: bool = True) -> InstalledIntegration:
    found = find_plugin("microsoft365", [str(_CAPAS_ROOT)])
    assert found is not None and found.valid and found.manifest is not None
    integration = integration_from_manifest(parse_manifest(found.manifest))
    assert integration is not None
    return InstalledIntegration(integration, uuid.uuid4(), available=available)


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list[InstalledIntegration]:
    items = [_microsoft365()]

    async def fake(_db: Any) -> list[InstalledIntegration]:
        return items

    monkeypatch.setattr(oauth_api, "installed_integrations", fake)
    return items


async def _start(body: dict[str, Any]) -> httpx.Response:
    token = get_identity_provider().mint(tenant_id=uuid.uuid4(), subject="op", role="org_admin")
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.post(
                "/api/v1/oauth/microsoft/start",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )


def _scopes(r: httpx.Response) -> list[str]:
    assert r.status_code == 200, r.text
    url = httpx.URL(r.json()["authorizationUrl"])
    return str(url.params["scope"]).split()


def test_the_microsoft365_capa_declares_teams_as_me() -> None:
    option = _microsoft365().integration.scope_options["teams_as_me"]
    assert set(option.scopes) == TEAMS
    assert "Chat.Create" not in option.scopes
    assert option.label


async def test_a_plain_connect_asks_for_the_tool_scopes_only(
    redis_url: str, installed: list[InstalledIntegration]
) -> None:
    assert _scopes(await _start({"owner": "me"})) == list(MICROSOFT_TOOL_SCOPES)


async def test_switching_teams_as_me_on_adds_its_scopes(
    redis_url: str, installed: list[InstalledIntegration]
) -> None:
    scopes = _scopes(await _start({"owner": "me", "scopeOptions": ["teams_as_me"]}))
    assert scopes[: len(MICROSOFT_TOOL_SCOPES)] == list(MICROSOFT_TOOL_SCOPES)
    assert set(scopes[len(MICROSOFT_TOOL_SCOPES) :]) == TEAMS


async def test_an_option_no_enabled_capa_declares_is_refused(
    redis_url: str, installed: list[InstalledIntegration]
) -> None:
    r = await _start({"owner": "me", "scopeOptions": ["everything"]})
    assert r.status_code == 422
    installed[:] = [_microsoft365(available=False)]
    r = await _start({"owner": "me", "scopeOptions": ["teams_as_me"]})
    assert r.status_code == 422


async def test_an_option_is_a_key_not_a_scope(
    redis_url: str, installed: list[InstalledIntegration]
) -> None:
    r = await _start({"owner": "me", "scopeOptions": ["Mail.ReadWrite.All"]})
    assert r.status_code == 422
