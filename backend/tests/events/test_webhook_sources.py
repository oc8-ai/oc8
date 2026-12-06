"""Pushed event sources: a capa that cannot be polled receives its events
through `POST /api/v1/events/{capa}/webhook/{tenant_id}`, verified by the
capa against one of the organisation's logins, and starts the agents that
listen on that login the same way a polled event does.

No request in this file carries an oc8 token: the capa's own signature is the
only thing that authenticates a call, and that is the property under test."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.events import sources, webhooks
from oc8.events.sources import PolledEvent, poll_tick
from oc8.runtime.queue import RunQueue
from oc8.triggers.service import create_trigger
from tests.conftest import AppSessionFactory
from tests.events.polled import (
    CREDENTIAL_TYPE,
    SECRET,
    agent,
    login,
    organisation,
    use_kek,
)

pytestmark = pytest.mark.asyncio

EVENT_TYPE = "message.pushed"


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    saved = dict(webhooks._SOURCES)
    yield
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(saved)


@dataclass
class FakeSource:
    """Verifies a call whose `x-test-signature` header is the login's
    password; parses a JSON list of `{"id", "text"}` into events."""

    verified_with: list[dict[str, str]] = field(default_factory=list)
    parsed_with: list[dict[str, str]] = field(default_factory=list)

    async def verify(
        self, headers: Mapping[str, str], body: bytes, credential: dict[str, str]
    ) -> bool:
        self.verified_with.append(dict(credential))
        return headers.get("x-test-signature") == credential.get("password")

    def parse(self, body: bytes, credential: dict[str, str]) -> list[PolledEvent]:
        self.parsed_with.append(dict(credential))
        return [
            PolledEvent(delivery_id=item["id"], payload=item, summary=item.get("text", ""))
            for item in json.loads(body)
        ]


@dataclass
class Pushed:
    tenant: uuid.UUID
    source: str
    tool_key: str
    credential_id: uuid.UUID
    agent_id: uuid.UUID


async def _install(
    app_session: AppSessionFactory, tenant: uuid.UUID, source: str, *, status: str = "enabled"
) -> str:
    tool_key = f"{source}_tools"
    async with app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name=source, type="tool_pack")
        db.add(capa)
        await db.flush()
        manifest = {
            "name": source,
            "version": "1.0.0",
            "type": "tool_pack",
            "triggers": [
                {
                    "type": EVENT_TYPE,
                    "label": "New message",
                    "webhook": True,
                    "config": [{"key": "room", "label": "Room", "default": ""}],
                }
            ],
            "tool_pack": {
                "connections": [
                    {"name": tool_key, "server_url": "", "credential_type": CREDENTIAL_TYPE}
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
                tenant_id=tenant, capa_id=capa.id, version_id=version.id, status=status
            )
        )
    return tool_key


async def _setup(
    app_session: AppSessionFactory, *, status: str = "enabled", fake: FakeSource | None = None
) -> tuple[Pushed, FakeSource]:
    tenant = uuid.uuid4()
    await organisation(app_session, tenant)
    source = f"push_{uuid.uuid4().hex[:10]}"
    tool_key = await _install(app_session, tenant, source, status=status)
    credential_id = await login(app_session, tenant)
    agent_id = await agent(app_session, tenant, tool_key=tool_key, credential_id=credential_id)
    fake = fake or FakeSource()
    webhooks.register_webhook_source(
        source,
        EVENT_TYPE,
        fake.verify,
        fake.parse,
        credential_type=CREDENTIAL_TYPE,
        merge=lambda configs: configs[0],
        match=lambda config, payload: (
            not config.get("room") or config["room"] == payload.get("room")
        ),
    )
    return Pushed(tenant, source, tool_key, credential_id, agent_id), fake


async def _trigger(
    app_session: AppSessionFactory,
    pushed: Pushed,
    *,
    agent_id: uuid.UUID | None = None,
    credential_id: uuid.UUID | None = None,
    config: dict[str, Any] | None = None,
) -> uuid.UUID:
    async with app_session(pushed.tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=pushed.tenant,
            agent_id=agent_id or pushed.agent_id,
            kind="event",
            task_text="Handle it",
            event_source=pushed.source,
            event_type=EVENT_TYPE,
            event_target_credential_id=credential_id or pushed.credential_id,
            event_config=config,
        )
        return trigger.id


async def _runs(app_session: AppSessionFactory, pushed: Pushed) -> list[m.AgentRun]:
    async with app_session(pushed.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.tenant_id == pushed.tenant)
                    .order_by(m.AgentRun.created_at)
                )
            )
            .scalars()
            .all()
        )


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


def _url(pushed: Pushed) -> str:
    return f"/api/v1/events/{pushed.source}/webhook/{pushed.tenant}"


def _body(*items: dict[str, Any]) -> bytes:
    return json.dumps(list(items)).encode()


async def _post(
    http: AsyncClient,
    url: str,
    body: bytes,
    *,
    signature: str = SECRET,
    sender: str = "203.0.113.10",
) -> Any:
    """`sender` is the address the deployment's proxy appended last."""
    return await http.post(
        url,
        content=body,
        headers={
            "content-type": "application/json",
            "x-test-signature": signature,
            "x-forwarded-for": f"198.51.100.99, {sender}",
        },
    )


async def test_a_verified_event_starts_exactly_one_run(app_session: AppSessionFactory) -> None:
    pushed, fake = await _setup(app_session)
    trigger_id = await _trigger(app_session, pushed)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))

    assert got.status_code == 200
    runs = await _runs(app_session, pushed)
    assert len(runs) == 1
    assert runs[0].context["trigger_id"] == str(trigger_id)
    assert runs[0].agent_id == pushed.agent_id
    assert "hello" in str(runs[0].context["task"])
    assert runs[0].context["event_payload"] == {"id": "a-1", "text": "hello"}
    # The capa read the login it verified with, secrets resolved.
    assert fake.parsed_with and fake.parsed_with[0]["password"] == SECRET


async def test_the_same_event_twice_starts_no_second_run(app_session: AppSessionFactory) -> None:
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async with _http() as http:
        first = await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))
        again = await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello (edited)"}))

    assert first.status_code == 200 and again.status_code == 200
    assert len(await _runs(app_session, pushed)) == 1


async def test_a_duplicate_is_still_refused_when_the_fast_store_forgot_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's idempotency key holds even without the 24 h claim."""
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async def _always_new(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(webhooks, "_claim", _always_new)
    async with _http() as http:
        await _post(http, _url(pushed), _body({"id": "a-1"}))
        await _post(http, _url(pushed), _body({"id": "a-1"}))
    assert len(await _runs(app_session, pushed)) == 1


async def test_a_bad_signature_is_refused_and_starts_nothing(
    app_session: AppSessionFactory,
) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}), signature="forged")

    assert got.status_code == 401
    assert SECRET not in got.text
    assert fake.parsed_with == [], "an unverified body is never parsed"
    assert await _runs(app_session, pushed) == []


async def test_a_verifier_that_raises_fails_closed(app_session: AppSessionFactory) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async def _boom(*_a: Any) -> bool:
        raise RuntimeError(f"cannot reach the key server with {SECRET}")

    webhooks.register_webhook_source(
        pushed.source, EVENT_TYPE, _boom, fake.parse, credential_type=CREDENTIAL_TYPE
    )
    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))
    assert got.status_code == 401
    assert SECRET not in got.text
    assert await _runs(app_session, pushed) == []


async def test_an_unknown_tenant_or_capa_is_not_found(app_session: AppSessionFactory) -> None:
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async with _http() as http:
        no_tenant = await _post(
            http, f"/api/v1/events/{pushed.source}/webhook/{uuid.uuid4()}", _body({"id": "a"})
        )
        no_capa = await _post(
            http, f"/api/v1/events/nope_capa/webhook/{pushed.tenant}", _body({"id": "a"})
        )

    assert no_tenant.status_code == 404
    assert no_capa.status_code == 404
    assert no_tenant.json() == no_capa.json(), "a wrong tenant and a wrong capa look alike"
    assert await _runs(app_session, pushed) == []


async def test_another_tenants_path_does_not_reach_this_tenants_login(
    app_session: AppSessionFactory,
) -> None:
    """A call signed for organisation A, sent to organisation B's path (where
    the capa is installed too, with another login), starts nothing anywhere."""
    pushed_a, _fa = await _setup(app_session)
    await _trigger(app_session, pushed_a)
    tenant_b = uuid.uuid4()
    await organisation(app_session, tenant_b)
    tool_key_b = await _install(app_session, tenant_b, pushed_a.source)
    cred_b = await login(app_session, tenant_b, secret="b-only-secret")
    agent_b = await agent(app_session, tenant_b, tool_key=tool_key_b, credential_id=cred_b)
    pushed_b = Pushed(tenant_b, pushed_a.source, tool_key_b, cred_b, agent_b)
    await _trigger(app_session, pushed_b)

    async with _http() as http:
        got = await _post(http, _url(pushed_b), _body({"id": "a-1"}), signature=SECRET)

    assert got.status_code == 401
    assert await _runs(app_session, pushed_a) == []
    assert await _runs(app_session, pushed_b) == []


async def test_an_installed_but_disabled_capa_is_not_found(
    app_session: AppSessionFactory,
) -> None:
    pushed, fake = await _setup(app_session, status="disabled")

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert got.status_code == 404
    assert fake.verified_with == []


async def test_a_body_over_256_kb_is_refused(app_session: AppSessionFactory) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    big = _body({"id": "a-1", "text": "x" * (256 * 1024)})
    async with _http() as http:
        got = await _post(http, _url(pushed), big)

    assert got.status_code == 413
    assert fake.verified_with == []
    assert await _runs(app_session, pushed) == []


async def test_a_login_over_its_verified_rate_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "RATE_PER_MINUTE", 2)

    async with _http() as http:
        codes = [
            (await _post(http, _url(pushed), _body({"id": f"a-{n}"}))).status_code for n in range(3)
        ]

    assert codes == [200, 200, 429]
    assert len(await _runs(app_session, pushed)) == 2


async def test_forged_calls_do_not_spend_the_verified_budget(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forged calls, however many, leave the organisation's budget alone: the
    real sender's next call still starts its run."""
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "RATE_PER_MINUTE", 1)

    async with _http() as http:
        forged = [
            (
                await _post(
                    http,
                    _url(pushed),
                    _body({"id": f"f-{n}"}),
                    signature="forged",
                    sender=f"192.0.2.{n + 1}",
                )
            ).status_code
            for n in range(5)
        ]
        real = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert forged == [401] * 5
    assert real.status_code == 200
    assert len(await _runs(app_session, pushed)) == 1


async def test_one_forging_address_trips_its_own_limit_and_no_one_elses(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 2)

    async with _http() as http:
        forged = [
            (
                await _post(
                    http, _url(pushed), _body({"id": "f"}), signature="forged", sender="192.0.2.7"
                )
            ).status_code
            for _ in range(3)
        ]
        verified_tries = len(fake.verified_with)
        real = await _post(http, _url(pushed), _body({"id": "a-1"}), sender="203.0.113.10")

    assert forged == [401, 401, 429]
    assert verified_tries == 2, "a call over the address's limit is never verified"
    assert real.status_code == 200
    assert len(await _runs(app_session, pushed)) == 1


async def test_only_the_last_forwarded_address_counts(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller cannot dodge its limit by writing its own X-Forwarded-For:
    only the entry the deployment's proxy appended is the sender."""
    pushed, _fake = await _setup(app_session)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 1)

    async with _http() as http:
        codes = []
        for n in range(2):
            got = await http.post(
                _url(pushed),
                content=_body({"id": "f"}),
                headers={
                    "x-test-signature": "forged",
                    "x-forwarded-for": f"10.0.0.{n}, 192.0.2.7",
                },
            )
            codes.append(got.status_code)

    assert codes == [401, 429]


async def test_the_login_that_verifies_is_the_one_whose_agents_start(
    app_session: AppSessionFactory,
) -> None:
    """Two logins of the type: the call verifies with the second, so only the
    agent listening on the second starts."""
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    other_cred = await login(app_session, pushed.tenant, username="bob", secret="second-secret")
    other_agent = await agent(
        app_session, pushed.tenant, tool_key=pushed.tool_key, credential_id=other_cred
    )
    other_trigger = await _trigger(
        app_session, pushed, agent_id=other_agent, credential_id=other_cred
    )

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}), signature="second-secret")

    assert got.status_code == 200
    runs = await _runs(app_session, pushed)
    assert [(r.agent_id, r.context["trigger_id"]) for r in runs] == [
        (other_agent, str(other_trigger))
    ]
    assert fake.parsed_with == [fake.parsed_with[0]]
    assert fake.parsed_with[0]["password"] == "second-secret"


async def test_one_event_starts_one_run_per_agent_of_the_first_matching_trigger(
    app_session: AppSessionFactory,
) -> None:
    pushed, _fake = await _setup(app_session)
    room_a = await _trigger(app_session, pushed, config={"room": "a"})
    await _trigger(app_session, pushed, config={"room": "b"})
    anything = await _trigger(app_session, pushed)

    async with _http() as http:
        await _post(http, _url(pushed), _body({"id": "e-1", "room": "a"}))
        await _post(http, _url(pushed), _body({"id": "e-2", "room": "c"}))

    runs = await _runs(app_session, pushed)
    assert [r.context["trigger_id"] for r in runs] == [str(room_a), str(anything)]


async def test_the_poll_tick_leaves_a_pushed_trigger_alone(
    app_session: AppSessionFactory,
) -> None:
    pushed, _fake = await _setup(app_session)
    trigger_id = await _trigger(app_session, pushed)

    await poll_tick()

    async with app_session(pushed.tenant) as db:
        row = await db.scalar(
            select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger_id)
        )
        trigger = await db.get(m.Trigger, trigger_id)
    assert row is not None and row.last_error is None and row.failures == 0
    assert trigger is not None and trigger.enabled
    spec_registered = sources.get_poller(pushed.source, EVENT_TYPE)
    assert spec_registered is None


async def test_a_webhook_source_needs_its_login_type() -> None:
    from oc8.capas.contributions import PluginContributions

    contrib = PluginContributions("p")

    async def verify(*_a: Any) -> bool:
        return True

    def parse(*_a: Any) -> list[PolledEvent]:
        return []

    with pytest.raises(ValueError):
        contrib.add_webhook_source(EVENT_TYPE, verify, parse, credential_type="")
    with pytest.raises(ValueError):
        contrib.add_webhook_source(EVENT_TYPE, verify, parse, credential_type="t", merge=dict)
    contrib.add_webhook_source(EVENT_TYPE, verify, parse, credential_type="t")
    assert set(contrib.webhook_sources) == {EVENT_TYPE}
