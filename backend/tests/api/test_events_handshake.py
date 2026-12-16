"""`GET /events/{capa}/webhook/{tenant_id}`: Meta's verification handshake
for a pushed event source.

Meta registers a callback only after it answers a `GET` with `hub.mode`,
`hub.verify_token` and `hub.challenge` by echoing the challenge. Core tries
the organisation's own logins of the source's type and asks the capa's
`handshake(query, credential)`; the first challenge it hands back is the
answer. Everything else -- an unknown organisation or capa, a source without
a handshake, a wrong token -- is the same 404. No request here carries an
oc8 token."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.events import webhooks
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member
from tests.events.polled import CREDENTIAL_TYPE, SECRET, login, organisation, use_kek

pytestmark = pytest.mark.asyncio

EVENT_TYPE = "message.pushed"


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _limits(redis_url: str) -> None:
    """The sender limit lives in Redis; requesting the fixture binds it."""


@pytest.fixture(autouse=True)
def _behind_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    saved = dict(webhooks._SOURCES)
    yield
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(saved)


def handshake(query: Mapping[str, str], credential: Mapping[str, Any]) -> str | None:
    """Meta's rule, with the login's password as the verify token."""
    if query.get("hub.mode") != "subscribe":
        return None
    if query.get("hub.verify_token") != credential.get("password"):
        return None
    return query.get("hub.challenge")


async def _install(app_session: AppSessionFactory, tenant: uuid.UUID, source: str) -> None:
    async with app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name=source, type="tool_pack")
        db.add(capa)
        await db.flush()
        manifest = {
            "name": source,
            "version": "1.0.0",
            "type": "tool_pack",
            "triggers": [{"type": EVENT_TYPE, "label": "New message", "webhook": True}],
            "tool_pack": {
                "connections": [
                    {
                        "name": f"{source}_tools",
                        "server_url": "",
                        "credential_type": CREDENTIAL_TYPE,
                    }
                ]
            },
        }
        version = m.CapaVersion(
            tenant_id=tenant, capa_id=capa.id, semver="1.0.0", manifest=manifest, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        db.add(
            m.CapaInstallation(
                tenant_id=tenant, capa_id=capa.id, version_id=version.id, status="enabled"
            )
        )


async def _setup(
    app_session: AppSessionFactory, *, with_handshake: Any = handshake
) -> tuple[uuid.UUID, str]:
    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    source = f"push_{uuid.uuid4().hex[:10]}"
    await _install(app_session, tenant, source)
    await login(app_session, tenant)
    webhooks.register_webhook_source(
        source,
        EVENT_TYPE,
        lambda headers, body, credential: False,
        lambda body, credential: [],
        credential_type=CREDENTIAL_TYPE,
        handshake=with_handshake,
    )
    return tenant, source


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _get(
    http: AsyncClient,
    source: str,
    tenant: uuid.UUID,
    *,
    token: str = SECRET,
    challenge: str = "1158201444",
    mode: str = "subscribe",
    sender: str = "203.0.113.10",
) -> Any:
    return await http.get(
        f"/api/v1/events/{source}/webhook/{tenant}",
        params={"hub.mode": mode, "hub.verify_token": token, "hub.challenge": challenge},
        headers={"x-forwarded-for": f"198.51.100.99, {sender}"},
    )


async def test_get_handshake_echoes_challenge_for_matching_token(
    app_session: AppSessionFactory,
) -> None:
    tenant, source = await _setup(app_session)
    async with _http() as http:
        got = await _get(http, source, tenant)
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("text/plain")
    assert got.text == "1158201444"


async def test_get_handshake_tries_each_organisation_login(
    app_session: AppSessionFactory,
) -> None:
    tenant, source = await _setup(app_session)
    await login(app_session, tenant, username="bob", secret="bobs-token")
    async with _http() as http:
        got = await _get(http, source, tenant, token="bobs-token")
    assert got.status_code == 200 and got.text == "1158201444"


async def test_get_handshake_wrong_token_404(app_session: AppSessionFactory) -> None:
    tenant, source = await _setup(app_session)
    async with _http() as http:
        wrong = await _get(http, source, tenant, token="guess")
        mode = await _get(http, source, tenant, mode="unsubscribe")
    assert wrong.status_code == 404
    assert mode.status_code == 404
    assert "1158201444" not in wrong.text


async def test_get_handshake_never_uses_a_persons_login(app_session: AppSessionFactory) -> None:
    tenant, source = await _setup(app_session)
    owner = await member(app_session, tenant, "own@example.test")
    await login(app_session, tenant, username="own", secret="persons-token", owner=owner)
    async with _http() as http:
        got = await _get(http, source, tenant, token="persons-token")
    assert got.status_code == 404


async def test_get_handshake_tries_at_most_max_candidates(
    app_session: AppSessionFactory,
) -> None:
    tenant, source = await _setup(app_session)
    for n in range(webhooks.MAX_CANDIDATES):
        await login(app_session, tenant, username=f"u{n}", secret=f"s-{n}")
    async with _http() as http:
        last = await _get(http, source, tenant, token=f"s-{webhooks.MAX_CANDIDATES - 1}")
        first = await _get(http, source, tenant, token=f"s-{webhooks.MAX_CANDIDATES - 2}")
    assert last.status_code == 404, "the sixth login is past the cap"
    assert first.status_code == 200


async def test_get_handshake_refuses_a_challenge_it_would_not_echo(
    app_session: AppSessionFactory,
) -> None:
    tenant, source = await _setup(app_session)
    async with _http() as http:
        script = await _get(http, source, tenant, challenge="<script>alert(1)</script>")
        long = await _get(http, source, tenant, challenge="a" * 129)
        empty = await _get(http, source, tenant, challenge="")
        longest = await _get(http, source, tenant, challenge="A-_9" * 32)
    assert script.status_code == 404
    assert long.status_code == 404
    assert empty.status_code == 404
    assert longest.status_code == 200 and longest.text == "A-_9" * 32


async def test_get_handshake_unknown_tenant_or_capa_404(app_session: AppSessionFactory) -> None:
    tenant, source = await _setup(app_session)
    async with _http() as http:
        no_tenant = await _get(http, source, uuid.uuid4())
        no_capa = await _get(http, f"nope_{uuid.uuid4().hex[:8]}", tenant)
    assert no_tenant.status_code == 404
    assert no_capa.status_code == 404


async def test_get_handshake_source_without_handshake_404(
    app_session: AppSessionFactory,
) -> None:
    tenant, source = await _setup(app_session, with_handshake=None)
    async with _http() as http:
        got = await _get(http, source, tenant)
    assert got.status_code == 404


async def test_get_handshake_that_raises_fails_closed(app_session: AppSessionFactory) -> None:
    def broken(query: Mapping[str, str], credential: Mapping[str, Any]) -> str | None:
        raise RuntimeError(f"cannot check {credential.get('password')}")

    tenant, source = await _setup(app_session, with_handshake=broken)
    async with _http() as http:
        got = await _get(http, source, tenant)
    assert got.status_code == 404
    assert SECRET not in got.text


async def test_get_handshake_rate_limited(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, source = await _setup(app_session)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 1)
    async with _http() as http:
        first = await _get(http, source, tenant, token="guess")
        second = await _get(http, source, tenant)
        elsewhere = await _get(http, source, tenant, sender="203.0.113.77")
    assert first.status_code == 404
    assert second.status_code == 429
    assert elsewhere.status_code == 200


async def test_failed_handshakes_count_towards_the_lockout(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, source = await _setup(app_session)
    monkeypatch.setattr(webhooks, "FAILED_VERIFY_PER_MINUTE", 1)
    async with _http() as http:
        for n in range(2):
            await _get(http, source, tenant, token="guess", sender=f"203.0.113.{n + 1}")
    assert await webhooks._locked(tenant)


async def test_a_handshake_must_be_callable() -> None:
    with pytest.raises(ValueError, match="handshake"):
        webhooks.make_source(
            lambda h, b, c: False,
            lambda b, c: [],
            credential_type=CREDENTIAL_TYPE,
            handshake="not callable",  # type: ignore[arg-type]
        )


async def test_a_locked_organisation_refuses_the_handshake_of_a_routed_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check names no routing value, so while the organisation is locked a
    capa whose sources all route refuses it like any unroutable call."""
    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    source = f"push_{uuid.uuid4().hex[:10]}"
    await _install(app_session, tenant, source)
    await login(app_session, tenant)
    webhooks.register_webhook_source(
        source,
        EVENT_TYPE,
        lambda headers, body, credential: False,
        lambda body, credential: [],
        credential_type=CREDENTIAL_TYPE,
        routing_field="username",
        route=lambda headers, body: headers.get("x-test-route"),
        handshake=handshake,
    )
    monkeypatch.setattr(webhooks, "FAILED_VERIFY_PER_MINUTE", 1)
    async with _http() as http:
        before = await _get(http, source, tenant)
        for n in range(2):
            await _get(http, source, tenant, token="guess", sender=f"203.0.113.{n + 1}")
        locked = await _get(http, source, tenant, sender="203.0.113.50")
    assert before.status_code == 200
    assert locked.status_code == 429
