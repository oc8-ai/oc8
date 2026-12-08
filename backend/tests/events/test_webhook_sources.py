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
from tests.connections.helpers import member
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
def _behind_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test client connects from 127.0.0.1, standing in for the
    deployment's own proxy, which appends the sender to X-Forwarded-For."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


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


def _route(headers: Mapping[str, str], _body: bytes) -> str | None:
    return headers.get("x-test-route")


async def _setup(
    app_session: AppSessionFactory,
    *,
    status: str = "enabled",
    fake: FakeSource | None = None,
    routed: bool = False,
) -> tuple[Pushed, FakeSource]:
    """`routed`: the source routes by the login's `username` (anna), read
    from the call's `x-test-route` header."""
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
        routing_field="username" if routed else "",
        route=_route if routed else None,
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
    route: str | None = "anna",
) -> Any:
    """`sender` is the address the deployment's proxy appended last; `route`
    the login a routed source is told the call is for."""
    headers = {
        "content-type": "application/json",
        "x-test-signature": signature,
        "x-forwarded-for": f"198.51.100.99, {sender}",
    }
    if route is not None:
        headers["x-test-route"] = route
    return await http.post(url, content=body, headers=headers)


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


# --- fix round 2 --------------------------------------------------------------


async def _org_login(
    app_session: AppSessionFactory, pushed: Pushed, *, username: str, secret: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Another organisation login of the type, an agent fixed to it, and a
    trigger on it: `(credential, agent, trigger)`."""
    cred = await login(app_session, pushed.tenant, username=username, secret=secret)
    agent_id = await agent(app_session, pushed.tenant, tool_key=pushed.tool_key, credential_id=cred)
    trigger_id = await _trigger(app_session, pushed, agent_id=agent_id, credential_id=cred)
    return cred, agent_id, trigger_id


async def test_two_logins_that_both_verify_are_refused_as_ambiguous(
    app_session: AppSessionFactory,
) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    await _org_login(app_session, pushed, username="bob", secret=SECRET)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert got.status_code == 409
    assert fake.parsed_with == []
    assert await _runs(app_session, pushed) == []


async def test_a_persons_own_login_is_never_a_candidate(app_session: AppSessionFactory) -> None:
    """Only the organisation's logins are verified against: a person's login
    whose secret would verify starts nothing."""
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    owner = await member(app_session, pushed.tenant, "own@example.test")
    await login(app_session, pushed.tenant, username="own", secret="persons-secret", owner=owner)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}), signature="persons-secret")

    assert got.status_code == 401
    assert all(c["password"] != "persons-secret" for c in fake.verified_with)
    assert await _runs(app_session, pushed) == []


async def test_a_trigger_on_a_persons_login_is_refused(app_session: AppSessionFactory) -> None:
    from oc8.triggers.service import InvalidTriggerConfig

    pushed, _fake = await _setup(app_session)
    owner = await member(app_session, pushed.tenant, "own@example.test")
    cred = await login(app_session, pushed.tenant, username="own", owner=owner)
    with pytest.raises(InvalidTriggerConfig, match="organisation login"):
        async with app_session(pushed.tenant) as db:
            await create_trigger(
                db,
                tenant_id=pushed.tenant,
                agent_id=pushed.agent_id,
                kind="event",
                task_text="Handle it",
                event_source=pushed.source,
                event_type=EVENT_TYPE,
                event_target_credential_id=cred,
                created_by_member_id=owner,
                acts_for_creator=True,
            )


async def test_a_routed_call_verifies_only_the_login_it_names(
    app_session: AppSessionFactory,
) -> None:
    pushed, fake = await _setup(app_session, routed=True)
    await _trigger(app_session, pushed)
    _cred, bob_agent, bob_trigger = await _org_login(
        app_session, pushed, username="bob", secret="bob-secret"
    )

    async with _http() as http:
        got = await _post(
            http, _url(pushed), _body({"id": "a-1"}), signature="bob-secret", route="bob"
        )
        nowhere = await _post(http, _url(pushed), _body({"id": "a-2"}), route="carol")

    assert got.status_code == 200
    assert [c["username"] for c in fake.verified_with] == ["bob"], "one login verified"
    runs = await _runs(app_session, pushed)
    assert [(r.agent_id, r.context["trigger_id"]) for r in runs] == [(bob_agent, str(bob_trigger))]
    assert nowhere.status_code == 401


async def test_a_routing_value_in_another_case_reaches_the_same_login(
    app_session: AppSessionFactory,
) -> None:
    """An app id kept as `ANNA` and named `anna` by the call (or the other way
    round) is the same login."""
    pushed, fake = await _setup(app_session, routed=True)
    await _trigger(app_session, pushed)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}), route="AnNa")

    assert got.status_code == 200
    assert [c["username"] for c in fake.verified_with] == ["anna"]


async def test_at_most_five_logins_are_tried(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, fake = await _setup(app_session)
    for n in range(5):
        await login(app_session, pushed.tenant, username=f"u{n}", secret=f"s-{n}")

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}), signature="s-4")

    assert got.status_code == 401, "the sixth login is past the cap"
    assert len(fake.verified_with) == 5


async def test_a_saved_login_may_not_share_a_routing_value(
    app_session: AppSessionFactory,
) -> None:
    from oc8.capas.manifest import CredentialTypeSpec, SetupFieldSpec
    from oc8.credentials import service
    from oc8.credentials.registry import CORE_CREDENTIAL_TYPES

    pushed, _fake = await _setup(app_session, routed=True)
    owner = await member(app_session, pushed.tenant, "own@example.test")
    CORE_CREDENTIAL_TYPES[CREDENTIAL_TYPE] = CredentialTypeSpec(
        name=CREDENTIAL_TYPE,
        display_name="Test",
        fields=[
            SetupFieldSpec(key="username", label="User"),
            SetupFieldSpec(key="password", label="Password", kind="password"),
        ],
    )
    try:
        async with app_session(pushed.tenant) as db:
            with pytest.raises(service.DuplicateRoutingValue):
                await service.create_credential(
                    db,
                    tenant_id=pushed.tenant,
                    name="Second anna",
                    credential_type=CREDENTIAL_TYPE,
                    field_values={"username": "anna", "password": "x"},
                )
            with pytest.raises(service.DuplicateRoutingValue):
                await service.create_credential(
                    db,
                    tenant_id=pushed.tenant,
                    name="Shouting anna",
                    credential_type=CREDENTIAL_TYPE,
                    field_values={"username": "ANNA", "password": "x"},
                )
            # A person's own login is never routed to: no conflict.
            await service.create_credential(
                db,
                tenant_id=pushed.tenant,
                name="Own anna",
                credential_type=CREDENTIAL_TYPE,
                field_values={"username": "anna", "password": "x"},
                owner_member_id=owner,
            )
            bob = await service.create_credential(
                db,
                tenant_id=pushed.tenant,
                name="Bob",
                credential_type=CREDENTIAL_TYPE,
                field_values={"username": "bob", "password": "x"},
            )
            with pytest.raises(service.DuplicateRoutingValue):
                await service.update_credential(
                    db,
                    tenant_id=pushed.tenant,
                    credential_id=bob.id,
                    field_values={"username": "anna"},
                )
            # Saving it unchanged is no conflict with itself.
            await service.update_credential(
                db, tenant_id=pushed.tenant, credential_id=bob.id, field_values={"username": "bob"}
            )
    finally:
        CORE_CREDENTIAL_TYPES.pop(CREDENTIAL_TYPE, None)


async def test_a_sync_verifier_runs_off_the_loop_and_times_out(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    threads: list[str] = []

    def slow(headers: Mapping[str, str], body: bytes, credential: dict[str, str]) -> bool:
        threads.append(threading.current_thread().name)
        time.sleep(0.5)
        return True

    webhooks.register_webhook_source(
        pushed.source, EVENT_TYPE, slow, fake.parse, credential_type=CREDENTIAL_TYPE
    )
    monkeypatch.setattr(webhooks, "CALL_TIMEOUT_SECONDS", 0.1)
    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert got.status_code == 401
    assert threads and threads[0] != threading.main_thread().name
    assert await _runs(app_session, pushed) == []


async def test_an_async_verifier_that_hangs_fails_closed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    pushed, fake = await _setup(app_session)

    async def hang(*_a: Any) -> bool:
        await asyncio.sleep(5)
        return True

    webhooks.register_webhook_source(
        pushed.source, EVENT_TYPE, hang, fake.parse, credential_type=CREDENTIAL_TYPE
    )
    monkeypatch.setattr(webhooks, "CALL_TIMEOUT_SECONDS", 0.1)
    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))
    assert got.status_code == 401


async def test_the_run_is_queued_before_the_answer_and_a_failure_is_retried(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 200 means the run is queued; a failed intake answers 500 and lets
    go of the event, so the sender's retry delivers it."""
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    real = webhooks._dispatch

    async def broken(*_a: Any) -> int:
        raise RuntimeError("database went away")

    async with _http() as http:
        monkeypatch.setattr(webhooks, "_dispatch", broken)
        failed = await _post(http, _url(pushed), _body({"id": "a-1"}))
        assert await _runs(app_session, pushed) == []
        monkeypatch.setattr(webhooks, "_dispatch", real)
        retried = await _post(http, _url(pushed), _body({"id": "a-1"}))
        # Seen when the answer is read: not left to run after it.
        assert len(await _runs(app_session, pushed)) == 1

    assert failed.status_code == 500
    assert retried.status_code == 200


async def test_an_enabled_capa_without_a_loaded_source_is_unavailable(
    app_session: AppSessionFactory,
) -> None:
    pushed, _fake = await _setup(app_session)
    webhooks._SOURCES.pop((pushed.source, EVENT_TYPE))

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))
    assert got.status_code == 503


async def test_the_sender_limit_comes_before_the_body_is_read(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed, _fake = await _setup(app_session)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 1)
    big = _body({"id": "a-1", "text": "x" * (256 * 1024)})

    async with _http() as http:
        first = await _post(http, _url(pushed), big)
        second = await _post(http, _url(pushed), big)

    assert first.status_code == 413
    assert second.status_code == 429


async def test_a_chunked_body_over_the_cap_is_refused(app_session: AppSessionFactory) -> None:
    pushed, fake = await _setup(app_session)
    await _trigger(app_session, pushed)

    async def chunks() -> AsyncIterator[bytes]:
        yield b'[{"id": "a-1", "text": "'
        for _ in range(40):
            yield b"x" * 8192
        yield b'"}]'

    async with _http() as http:
        got = await http.post(
            _url(pushed),
            content=chunks(),
            headers={"x-test-signature": SECRET, "x-forwarded-for": "203.0.113.10"},
        )

    assert got.request.headers.get("content-length") is None
    assert got.status_code == 413
    assert fake.verified_with == []


async def test_events_past_the_per_call_limit_are_dropped_and_logged(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "MAX_EVENTS_PER_CALL", 2)

    with caplog.at_level("WARNING", logger="oc8.events.webhooks"):
        async with _http() as http:
            got = await _post(http, _url(pushed), _body({"id": "a"}, {"id": "b"}, {"id": "c"}))

    assert got.status_code == 200
    assert len(await _runs(app_session, pushed)) == 2
    assert any("1 dropped" in r.getMessage() for r in caplog.records)


async def test_forged_calls_from_many_addresses_lock_out_forgers_not_the_platform(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forged calls from many addresses trip the organisation's failure cap;
    from then on calls that name no login are refused before the database
    is read, while the platform's signed calls, which do, still start runs."""
    pushed, fake = await _setup(app_session, routed=True)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "FAILED_VERIFY_PER_MINUTE", 3)

    async with _http() as http:
        forged = [
            (
                await _post(
                    http,
                    _url(pushed),
                    _body({"id": f"f-{n}"}),
                    signature="forged",
                    sender=f"192.0.2.{n + 1}",
                    route=None,
                )
            ).status_code
            for n in range(6)
        ]
        verified_tries = len(fake.verified_with)
        real = await _post(http, _url(pushed), _body({"id": "a-1"}), sender="203.0.113.10")

    assert forged == [401, 401, 401, 401, 429, 429]
    assert verified_tries == 0, "an unroutable call is never verified"
    assert real.status_code == 200
    assert len(await _runs(app_session, pushed)) == 1


async def test_the_lockout_lets_signed_calls_through_even_when_all_share_one_bucket(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without trusted proxies every caller is the proxy's address: forged
    calls lock the organisation, and the platform's signed call, from that
    same address, still goes through."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    pushed, _fake = await _setup(app_session, routed=True)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "FAILED_VERIFY_PER_MINUTE", 2)

    async with _http() as http:
        forged = [
            (
                await _post(
                    http, _url(pushed), _body({"id": f"f-{n}"}), signature="forged", route=None
                )
            ).status_code
            for n in range(4)
        ]
        real = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert forged[-1] == 429
    assert real.status_code == 200
    assert len(await _runs(app_session, pushed)) == 1


async def test_a_webhook_source_that_routes_needs_both_halves() -> None:
    from oc8.capas.contributions import PluginContributions

    contrib = PluginContributions("p")

    async def verify(*_a: Any) -> bool:
        return True

    def parse(*_a: Any) -> list[PolledEvent]:
        return []

    with pytest.raises(ValueError):
        contrib.add_webhook_source(
            EVENT_TYPE, verify, parse, credential_type="t", routing_field="app_id"
        )
    with pytest.raises(ValueError):
        contrib.add_webhook_source(EVENT_TYPE, verify, parse, credential_type="t", route=_route)
    contrib.add_webhook_source(
        EVENT_TYPE, verify, parse, credential_type="t", routing_field="app_id", route=_route
    )


async def test_a_retry_after_a_partial_intake_fires_only_the_agents_still_missing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two agents listen on the login; queuing the second one's run fails, so
    the call answers 500. The retry skips the first agent (its run exists)
    and queues the second's: one run each, never two."""
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    second = await agent(
        app_session, pushed.tenant, tool_key=pushed.tool_key, credential_id=pushed.credential_id
    )
    await _trigger(app_session, pushed, agent_id=second)
    from oc8.events import sources as event_sources

    real_fire = event_sources._fire
    calls = {"n": 0}

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("lost the database mid-intake")
        return await real_fire(*args, **kwargs)

    async with _http() as http:
        monkeypatch.setattr(event_sources, "_fire", flaky)
        failed = await _post(http, _url(pushed), _body({"id": "a-1"}))
        after_failure = [r.agent_id for r in await _runs(app_session, pushed)]
        retried = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert failed.status_code == 500
    assert after_failure == [pushed.agent_id]
    assert retried.status_code == 200
    runs = await _runs(app_session, pushed)
    assert sorted(str(r.agent_id) for r in runs) == sorted([str(pushed.agent_id), str(second)])


async def test_verified_calls_give_their_address_slot_back(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform's shared egress sends every real call from one address:
    verified calls do not use up that address's limit, forged ones do."""
    pushed, _fake = await _setup(app_session)
    await _trigger(app_session, pushed)
    monkeypatch.setattr(webhooks, "UNVERIFIED_RATE_PER_MINUTE", 2)

    async with _http() as http:
        real = [
            (await _post(http, _url(pushed), _body({"id": f"a-{n}"}))).status_code for n in range(5)
        ]
        forged = [
            (await _post(http, _url(pushed), _body({"id": "f"}), signature="forged")).status_code
            for _ in range(3)
        ]

    assert real == [200] * 5
    assert forged == [401, 401, 429]
    assert len(await _runs(app_session, pushed)) == 5


@dataclass
class TenantAwareSource(FakeSource):
    parsed_for: list[uuid.UUID | None] = field(default_factory=list)

    def parse(
        self, body: bytes, credential: dict[str, str], *, tenant_id: uuid.UUID | None = None
    ) -> list[PolledEvent]:
        self.parsed_for.append(tenant_id)
        return super().parse(body, credential)


async def test_a_parse_that_asks_for_the_organisation_is_told_it(
    app_session: AppSessionFactory,
) -> None:
    fake = TenantAwareSource()
    pushed, _ = await _setup(app_session, fake=fake)
    await _trigger(app_session, pushed)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1"}))

    assert got.status_code == 200
    assert fake.parsed_for == [pushed.tenant]


async def test_the_lockout_check_loads_no_capa_from_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the organisation's capas are looked at, a locked organisation's
    call names a capa: core must not find or load it from disk for that."""
    from oc8.capas import discovery, loader

    async def locked(_tenant: uuid.UUID) -> bool:
        return True

    def must_not(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("loaded a capa before checking the organisation")

    monkeypatch.setattr(webhooks, "_locked", locked)
    monkeypatch.setattr(discovery, "find_plugin", must_not)
    monkeypatch.setattr(loader, "load_plugin", must_not)
    refused = await webhooks.refused_by_lockout(
        f"not_loaded_{uuid.uuid4().hex[:8]}", uuid.uuid4(), {}, b"{}"
    )
    assert refused is False
