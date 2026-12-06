"""`channel.setup.validate` -- setup-time proof that a submitted app id and
app password actually work together, mirroring
telegram_approvals/whatsapp_approvals' own setup.py."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.credentials.errors import CredentialCheckFailed

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    for _stale in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
        del sys.modules[_stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


_Handler = Callable[[httpx.Request], httpx.Response]


def _install(monkeypatch: pytest.MonkeyPatch, handler: _Handler) -> None:
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_a_missing_app_id_is_rejected_before_any_call() -> None:
    from channel.setup import validate

    with pytest.raises(CredentialCheckFailed) as caught:
        await validate({"app_password": "pw"})
    assert (caught.value.reason, caught.value.detail) == ("invalid", "no app id submitted")


@pytest.mark.asyncio
async def test_a_missing_app_password_is_rejected_before_any_call() -> None:
    from channel.setup import validate

    with pytest.raises(CredentialCheckFailed) as caught:
        await validate({"app_id": "app-1"})
    assert (caught.value.reason, caught.value.detail) == ("invalid", "no app password submitted")


@pytest.mark.asyncio
async def test_a_working_registration_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    from channel.setup import validate

    _install(
        monkeypatch, lambda r: httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
    )
    await validate({"app_id": "app-1", "app_password": "pw"})


@pytest.mark.asyncio
async def test_a_rejected_registration_does_not_repeat_microsofts_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from channel.setup import validate

    _install(
        monkeypatch,
        lambda r: httpx.Response(
            401, json={"error": "invalid_client", "error_description": "bad secret"}
        ),
    )
    with pytest.raises(CredentialCheckFailed) as caught:
        await validate({"app_id": "app-1", "app_password": "wrong"})
    assert caught.value.reason == "auth"
    assert caught.value.detail == "Microsoft rejected this app registration (HTTP 401)"


@pytest.mark.asyncio
async def test_an_unreachable_microsoft_is_a_worded_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from channel.setup import validate

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    _install(monkeypatch, handler)
    with pytest.raises(CredentialCheckFailed) as caught:
        await validate({"app_id": "app-1", "app_password": "pw"})
    assert caught.value.reason == "unreachable"
    assert caught.value.detail == "Could not reach Microsoft"


@pytest.mark.asyncio
async def test_validate_uses_a_configured_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from channel.setup import validate

    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})

    _install(monkeypatch, handler)
    await validate({"app_id": "app-1", "app_password": "pw", "tenant_id": "contoso"})

    assert "contoso" in seen["url"]


@pytest.mark.asyncio
async def test_a_bot_already_kept_for_the_teams_tools_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One Azure Bot per capa, checked from this side too."""
    import uuid

    from channel import setup

    asked: list[tuple[uuid.UUID, str]] = []

    async def tools_bot_with(tenant_id: uuid.UUID, app_id: str) -> bool:
        asked.append((tenant_id, app_id))
        return True

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call to Microsoft")

    monkeypatch.setattr(setup, "tools_bot_with", tools_bot_with)
    _install(monkeypatch, handler)
    tenant = uuid.uuid4()
    with pytest.raises(CredentialCheckFailed) as caught:
        await setup.validate({"app_id": "app-1", "app_password": "pw"}, tenant_id=tenant)
    assert caught.value.reason == "invalid" and "Teams tools" in str(caught.value.detail)
    assert asked == [(tenant, "app-1")]
