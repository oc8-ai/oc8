"""`GET /channels/{channel}/webhook/{tenant_id}`: Meta's verification
handshake for an approval channel.

A channel that implements the optional `handshake(query) -> str | None`
answers it; the challenge it returns is echoed as `text/plain`. An unknown
organisation or channel, a channel without a handshake and a refused check
all answer the same 404. No request here carries an oc8 token."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.channels import ChannelCapabilities
from oc8.events import webhooks

pytestmark = pytest.mark.asyncio

CHANNEL = "fake"
TOKEN = "my-random-verify-token"


@dataclass
class FakeChannel:
    channel_id: str = CHANNEL
    asked: list[dict[str, str]] = field(default_factory=list)

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="internal")

    async def verify_inbound(self, *, headers: dict[str, str], body: bytes) -> bool:
        return False

    def parse_inbound(self, update: dict[str, Any]) -> Any:
        return None

    async def deliver(self, notice: Any, *, external_id: str) -> str | None:
        return None

    async def withdraw(self, *a: Any, **k: Any) -> None:
        return None

    def handshake(self, query: Mapping[str, str]) -> str | None:
        self.asked.append(dict(query))
        if query.get("hub.mode") != "subscribe" or query.get("hub.verify_token") != TOKEN:
            return None
        return query.get("hub.challenge")


@dataclass
class PlainChannel:
    """A channel without the optional handshake."""

    channel_id: str = CHANNEL

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="internal")

    async def verify_inbound(self, *, headers: dict[str, str], body: bytes) -> bool:
        return False

    def parse_inbound(self, update: dict[str, Any]) -> Any:
        return None

    async def deliver(self, notice: Any, *, external_id: str) -> str | None:
        return None

    async def withdraw(self, *a: Any, **k: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _limits(redis_url: str) -> None:
    """The sender limit lives in Redis; requesting the fixture binds it."""


@pytest.fixture(autouse=True)
def _behind_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


def _serve(monkeypatch: pytest.MonkeyPatch, impl: Any, tenant: uuid.UUID) -> None:
    async def _channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {CHANNEL: impl} if tenant_id == tenant else {}

    monkeypatch.setattr("oc8.api.v1.channels.channels_for_tenant", _channels)


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _get(
    http: AsyncClient,
    tenant: uuid.UUID,
    *,
    channel: str = CHANNEL,
    token: str = TOKEN,
    challenge: str = "1158201444",
    mode: str = "subscribe",
    sender: str = "203.0.113.10",
) -> Any:
    return await http.get(
        f"/api/v1/channels/{channel}/webhook/{tenant}",
        params={"hub.mode": mode, "hub.verify_token": token, "hub.challenge": challenge},
        headers={"x-forwarded-for": f"198.51.100.99, {sender}"},
    )


async def test_get_handshake_echoes_challenge_for_matching_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    impl = FakeChannel()
    _serve(monkeypatch, impl, tenant)
    async with _http() as http:
        got = await _get(http, tenant)
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("text/plain")
    assert got.text == "1158201444"
    assert impl.asked[0]["hub.verify_token"] == TOKEN


async def test_get_handshake_wrong_token_404(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    _serve(monkeypatch, FakeChannel(), tenant)
    async with _http() as http:
        wrong = await _get(http, tenant, token="guess")
        mode = await _get(http, tenant, mode="unsubscribe")
    assert wrong.status_code == 404
    assert mode.status_code == 404


async def test_get_handshake_refuses_a_challenge_it_would_not_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    _serve(monkeypatch, FakeChannel(), tenant)
    async with _http() as http:
        script = await _get(http, tenant, challenge="<b>hi</b>")
        long = await _get(http, tenant, challenge="9" * 129)
    assert script.status_code == 404
    assert long.status_code == 404


async def test_get_handshake_unknown_tenant_or_channel_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    _serve(monkeypatch, FakeChannel(), tenant)
    async with _http() as http:
        no_tenant = await _get(http, uuid.uuid4())
        no_channel = await _get(http, tenant, channel="telegram")
    assert no_tenant.status_code == 404
    assert no_channel.status_code == 404


async def test_get_handshake_channel_without_handshake_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    _serve(monkeypatch, PlainChannel(), tenant)
    async with _http() as http:
        got = await _get(http, tenant)
    assert got.status_code == 404


async def test_get_handshake_that_raises_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(FakeChannel):
        def handshake(self, query: Mapping[str, str]) -> str | None:
            raise RuntimeError("boom")

    tenant = uuid.uuid4()
    _serve(monkeypatch, Broken(), tenant)
    async with _http() as http:
        got = await _get(http, tenant)
    assert got.status_code == 404


async def test_get_handshake_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    _serve(monkeypatch, FakeChannel(), tenant)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 1)
    async with _http() as http:
        first = await _get(http, tenant, token="guess")
        second = await _get(http, tenant)
        elsewhere = await _get(http, tenant, sender="203.0.113.77")
    assert first.status_code == 404
    assert second.status_code == 429
    assert elsewhere.status_code == 200


async def test_repeated_wrong_tokens_lock_the_channel_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guessing the verify token counts towards the organisation's lockout,
    the same counter as the pushed-event webhooks; once locked, even the
    right token is refused with 429 before the channel is asked."""
    tenant = uuid.uuid4()
    impl = FakeChannel()
    _serve(monkeypatch, impl, tenant)
    monkeypatch.setattr(webhooks, "FAILED_VERIFY_PER_MINUTE", 2)
    async with _http() as http:
        guesses = [
            await _get(http, tenant, token=f"guess-{n}", sender=f"203.0.113.{n + 1}")
            for n in range(3)
        ]
        asked_before = len(impl.asked)
        right = await _get(http, tenant, sender="203.0.113.99")

    assert [g.status_code for g in guesses] == [404, 404, 404]
    assert await webhooks.organisation_locked(tenant)
    assert right.status_code == 429
    assert len(impl.asked) == asked_before, "a locked organisation's channel is not asked"
