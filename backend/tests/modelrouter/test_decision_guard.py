"""The router's pre-dispatch guard for decision calls (`ModelRouter.guard_decision`).

A decision model counts as local only if an admin marked it local AND, at
dispatch time, its endpoint is one the platform operator approved
(OC8_DECISION_LOCAL_ENDPOINTS) and resolves only to loopback or private
addresses. Restricted content never reaches anything else, and a model marked
local that fails either check is refused even for unrestricted content.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable

import httpx
import pytest

from oc8.config import Settings
from oc8.decide.types import DecisionRequest, DecisionUnavailable, Question
from oc8.modelrouter.decision_adapters.compatible import CompatibleDecisionAdapter
from oc8.modelrouter.decision_adapters.typesafe import TYPESAFE_BASE_URL
from oc8.modelrouter.router import ClassificationViolation, ModelRouter, TenantKeyRequired
from oc8.modelrouter.types import CompletionRequest, NeutralMessage

pytestmark = pytest.mark.asyncio

_HOSTS = {
    "laya.lan": ["10.0.0.7"],
    "laya.example.com": ["93.184.216.34"],
    "api.typesafe.ai": ["104.18.20.1"],
}


def _resolver(hosts: dict[str, list[str]] | None = None) -> Callable[[str], list[str]]:
    table = hosts or _HOSTS

    def resolve(host: str) -> list[str]:
        if host not in table:
            raise OSError(f"unknown host {host}")
        return list(table[host])

    return resolve


def _req(
    *,
    provider: str = "decision_compatible",
    base_url: str | None = "http://laya.lan:8000",
    locality: str = "local",
    restricted: bool = False,
    api_key: str | None = "sk-tenant",
) -> DecisionRequest:
    return DecisionRequest(
        provider=provider,
        model="jev-latest",
        context="the event text",
        questions={"q": Question(kind="yes_no", instructions="Is it urgent?")},
        tenant_id=uuid.uuid4(),
        request_id=uuid.uuid4(),
        contains_restricted=restricted,
        base_url=base_url,
        api_key=api_key,
        locality=locality,
    )


def _router(**settings: object) -> ModelRouter:
    # The platform operator approved laya.lan as a local decision endpoint.
    settings.setdefault("decision_local_endpoints", "laya.lan")
    return ModelRouter(Settings(**settings))  # type: ignore[arg-type]


_NOT_APPROVED = (
    "local decision models need an endpoint the platform operator has approved "
    "(OC8_DECISION_LOCAL_ENDPOINTS)"
)


async def test_restricted_decision_to_cloud_raises() -> None:
    router = _router()
    with pytest.raises(ClassificationViolation):
        router.guard_decision(
            _req(provider="typesafe", base_url=None, locality="cloud", restricted=True),
            resolver=_resolver(),
        )
    # A self-hosted provider is cloud too unless an admin marked it local,
    # even when its address happens to be private.
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(locality="cloud", restricted=True), resolver=_resolver())


async def test_restricted_decision_to_private_local_endpoint_is_pinned() -> None:
    router = _router()
    out = router.guard_decision(_req(restricted=True), resolver=_resolver())
    assert out.provider == "decision_compatible"
    assert out.base_url == "http://laya.lan:8000"
    assert out.pinned_ip == "10.0.0.7"


async def test_local_decision_endpoint_resolving_public_is_refused_at_dispatch() -> None:
    router = _router()
    req = _req(base_url="http://laya.lan:8000", restricted=True)
    # Saved while it resolved privately; DNS has since moved it to a public IP.
    moved = _resolver({"laya.lan": ["93.184.216.34"]})
    with pytest.raises(ClassificationViolation):
        router.guard_decision(req, resolver=moved)
    # No masquerading: refused even when the content is not restricted.
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(restricted=False), resolver=moved)
    with pytest.raises(ClassificationViolation):
        router.guard_decision(
            _req(base_url="https://laya.example.com", restricted=False), resolver=_resolver()
        )


async def test_local_decision_endpoint_is_rechecked_on_every_call() -> None:
    router = _router()
    calls: list[str] = []

    def resolve(host: str) -> list[str]:
        calls.append(host)
        return ["10.0.0.7"]

    router.guard_decision(_req(), resolver=resolve)
    router.guard_decision(_req(), resolver=resolve)
    assert calls == ["laya.lan", "laya.lan"]


async def test_local_decision_endpoint_with_mixed_resolution_is_refused() -> None:
    router = _router()
    with pytest.raises(ClassificationViolation):
        router.guard_decision(
            _req(restricted=True), resolver=_resolver({"laya.lan": ["10.0.0.7", "8.8.8.8"]})
        )


async def test_local_decision_model_without_base_url_is_refused() -> None:
    with pytest.raises(ClassificationViolation):
        _router().guard_decision(_req(base_url=None), resolver=_resolver())


async def test_local_typesafe_is_judged_on_the_url_it_really_calls() -> None:
    # The typesafe adapter always calls TypeSafe's own URL, whatever base URL
    # is stored, so a private stored URL must not make it local.
    router = _router()
    with pytest.raises(ClassificationViolation):
        router.guard_decision(
            _req(provider="jev", base_url="http://laya.lan:8000", restricted=True),
            resolver=_resolver(),
        )


async def test_cloud_decision_request_is_not_pinned() -> None:
    out = _router().guard_decision(
        _req(provider="jev", base_url=None, locality="cloud"), resolver=_resolver()
    )
    assert out.provider == "typesafe"
    assert out.pinned_ip is None


async def test_cloud_decision_endpoint_resolving_private_is_refused() -> None:
    # A cloud model's URL gets the outbound (SSRF) rules: no internal host.
    with pytest.raises(DecisionUnavailable) as info:
        _router().guard_decision(_req(locality="cloud"), resolver=_resolver())
    assert str(info.value) == (
        "this address is not reachable for a cloud decision model; "
        "a self-hosted model must be approved by the platform operator"
    )


async def test_cloud_decision_endpoint_resolving_public_is_pinned() -> None:
    out = _router().guard_decision(
        _req(locality="cloud", base_url="https://laya.example.com"), resolver=_resolver()
    )
    assert out.pinned_ip == "93.184.216.34"


async def test_strict_byok_applies_to_decision_providers() -> None:
    router = _router(require_tenant_model_key=True)
    for provider in ("typesafe", "jev", "decision_compatible", "laya"):
        with pytest.raises(TenantKeyRequired) as info:
            router.guard_decision(
                _req(provider=provider, api_key=None, locality="cloud"), resolver=_resolver()
            )
        canonical = "typesafe" if provider in ("typesafe", "jev") else "decision_compatible"
        assert str(info.value) == (
            f"provider '{canonical}' requires a per-tenant API key "
            f"(credential type '{canonical}_api_key'); none is configured for this tenant"
        )
    # For a cloud model BYOK comes first: no lookup happens for a keyless call.
    calls: list[str] = []

    def resolve(host: str) -> list[str]:
        calls.append(host)
        return ["93.184.216.34"]

    with pytest.raises(TenantKeyRequired):
        router.guard_decision(
            _req(api_key=None, locality="cloud", base_url="https://laya.example.com"),
            resolver=resolve,
        )
    assert calls == []
    assert router.guard_decision(_req(), resolver=_resolver()).api_key == "sk-tenant"
    # Off by default: a keyless self-hosted server is fine.
    assert _router().guard_decision(_req(api_key=None), resolver=_resolver()).api_key is None


async def test_verified_local_decision_model_is_exempt_from_strict_byok() -> None:
    # Like ollama for chat: a model marked local that passes the private
    # address check needs no tenant key.
    router = _router(require_tenant_model_key=True)
    out = router.guard_decision(_req(api_key=None, restricted=True), resolver=_resolver())
    assert out.pinned_ip == "10.0.0.7"
    assert out.api_key is None
    # Marked local but resolving publicly: refused as not local, never exempt.
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(api_key=None), resolver=_resolver({"laya.lan": ["8.8.8.8"]}))
    # Local typesafe fails the check (its fixed URL is public): no exemption.
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(provider="jev", api_key=None), resolver=_resolver())


async def test_no_approved_endpoint_means_no_local_decision_model() -> None:
    router = _router(decision_local_endpoints="")
    for url in ("http://127.0.0.1:9000", "http://laya.lan:8000"):
        with pytest.raises(ClassificationViolation) as info:
            router.guard_decision(
                _req(base_url=url),
                resolver=_resolver({"laya.lan": ["10.0.0.7"], "127.0.0.1": ["127.0.0.1"]}),
            )
        assert str(info.value) == _NOT_APPROVED


async def test_an_approved_cidr_with_a_private_address_is_local() -> None:
    router = _router(decision_local_endpoints="10.0.0.0/24")
    out = router.guard_decision(_req(restricted=True), resolver=_resolver())
    assert out.pinned_ip == "10.0.0.7"


async def test_a_private_address_that_is_not_approved_is_refused_without_detail() -> None:
    router = _router()
    hosts = {"internal.lan": ["10.0.0.9"], "127.0.0.1": ["127.0.0.1"]}
    for url in ("http://internal.lan:6379", "http://127.0.0.1:5432"):
        with pytest.raises(ClassificationViolation) as info:
            router.guard_decision(_req(base_url=url), resolver=_resolver(hosts))
        message = str(info.value)
        assert "10.0.0.9" not in message and "127.0.0.1" not in message
        assert info.value.__cause__ is None


async def test_byok_exemption_needs_an_approved_endpoint() -> None:
    # A keyless local model on an unapproved private address is refused,
    # never let through as "local".
    router = _router(require_tenant_model_key=True, decision_local_endpoints="")
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(api_key=None), resolver=_resolver())
    router = _router(require_tenant_model_key=True, decision_local_endpoints="other.lan")
    with pytest.raises(ClassificationViolation):
        router.guard_decision(_req(api_key=None), resolver=_resolver())


async def test_a_local_endpoint_failure_is_reported_without_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="redis says hi", request=request)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    out = _router().guard_decision(_req(), resolver=_resolver())
    for handler in (refuse, unreachable):
        adapter = CompatibleDecisionAdapter(
            out.base_url or "", "", transport=httpx.MockTransport(handler)
        )
        with caplog.at_level("INFO"), pytest.raises(DecisionUnavailable) as info:
            await adapter.decide(out)
        assert str(info.value) == "decision model not reachable"
        assert info.value.__cause__ is None
    # The detail stays in the server log.
    assert "503" in caplog.text and "ConnectError" in caplog.text


async def test_guard_decision_async_does_not_block_the_loop() -> None:
    router = _router()

    def slow(host: str) -> list[str]:
        time.sleep(0.3)
        return ["10.0.0.7"]

    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    try:
        out = await router.guard_decision_async(_req(), resolver=slow)
    finally:
        ticker.cancel()
    assert out.pinned_ip == "10.0.0.7"
    assert ticks >= 10


async def test_a_chat_provider_is_not_a_decision_provider() -> None:
    with pytest.raises(DecisionUnavailable):
        _router().guard_decision(_req(provider="openai"), resolver=_resolver())


async def test_chat_guard_unchanged_for_local_locality_flag() -> None:
    router = _router(openai_api_key="sk-platform")
    req = CompletionRequest(
        provider="openai",
        model="gpt-x",
        messages=[NeutralMessage(role="user", content="hi")],
        contains_restricted=True,
        local_model=True,
        base_url="http://10.0.0.7:8000/v1",
    )
    with pytest.raises(ClassificationViolation):
        router._guard_and_resolve(req)


async def test_adapter_sends_through_the_pinned_transport() -> None:
    seen: list[httpx.Request] = []

    class Stub(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "model": "laya-auto",
                    "answers": {"q": {"type": "noul", "noul": 0.9}},
                    "usage": {"input_tokens": 5, "output_tokens": 0},
                },
                request=request,
            )

    out = _router().guard_decision(_req(restricted=True), resolver=_resolver())
    assert out.pinned_ip == "10.0.0.7"
    # The injected transport is kept, as the pin's inner transport.
    adapter = CompatibleDecisionAdapter(out.base_url or "", out.api_key or "", transport=Stub())
    # Every call builds its own pin, so a retry with the same request works.
    for _ in range(2):
        result = await adapter.decide(out)
        assert result.answers["q"] is not None
    assert len(seen) == 2
    for request in seen:
        assert request.url.host == "10.0.0.7"
        assert request.headers["Host"] == "laya.lan:8000"
        assert request.extensions["sni_hostname"] == "laya.lan"


async def test_typesafe_default_url_is_unchanged() -> None:
    assert TYPESAFE_BASE_URL == "https://api.typesafe.ai"


async def test_a_login_in_the_base_url_is_refused_with_generic_text() -> None:
    router = _router()
    hosts = {**_HOSTS, "laya.lan": ["10.0.0.7"]}
    with pytest.raises(ClassificationViolation) as local:
        router.guard_decision(
            _req(base_url="http://user:pw@laya.lan:8000"), resolver=_resolver(hosts)
        )
    assert str(local.value) == _NOT_APPROVED
    with pytest.raises(DecisionUnavailable) as cloud:
        router.guard_decision(
            _req(base_url="https://user:pw@laya.example.com", locality="cloud"),
            resolver=_resolver(hosts),
        )
    assert "pw" not in str(cloud.value) and "laya" not in str(cloud.value)
