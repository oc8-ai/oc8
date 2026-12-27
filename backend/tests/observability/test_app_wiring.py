from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator

import pytest
from asgi_lifespan import LifespanManager

from oc8.main import create_app

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _reset_otel_providers() -> Iterator[None]:
    # test_app_starts_with_otel_console below installs a real SDK TracerProvider
    # via the app lifespan. shutdown_observability() only shuts down processors,
    # it doesn't (and in production shouldn't) unset the global provider -- OTel's
    # set_tracer_provider/set_meter_provider are "first write wins". Without this,
    # the provider bleeds into other test modules (e.g. tests/observability/test_setup.py)
    # collected afterwards. Mirrors the _reset fixture in test_setup.py.
    yield
    from opentelemetry import metrics, trace
    from opentelemetry.util._once import Once

    trace._TRACER_PROVIDER = None
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    metrics._METER_PROVIDER = None  # type: ignore[attr-defined]
    metrics._METER_PROVIDER_SET_ONCE = Once()  # type: ignore[attr-defined]


async def test_app_starts_with_otel_disabled() -> None:
    # The default (disabled) path must start and stop cleanly — the regression bar.
    app = create_app()
    async with LifespanManager(app):
        pass  # startup + shutdown run without error


@pytest.mark.parametrize(
    ("env", "base_url", "warned"),
    [
        # The case this exists for: a real deployment still on the default.
        ("prod", "http://localhost:8080", True),
        # ...and the two that must stay quiet. A laptop is what the default is
        # FOR, and an instance behind a real domain has nothing to warn about.
        ("dev", "http://localhost:8080", False),
        ("prod", "https://oc8.example.test", False),
    ],
)
async def test_a_localhost_link_base_is_warned_about_once_at_startup(
    caplog: pytest.LogCaptureFixture, env: str, base_url: str, warned: bool
) -> None:
    """Every reset/confirmation mail is built off `frontend_base_url`, and
    getting it wrong fails silently: the send succeeds, the endpoint says
    "check your inbox", and the link in that inbox goes nowhere. This log line
    is the only thing that connects that symptom to its cause."""
    from oc8.config import Settings
    from oc8.main import warn_about_unreachable_links

    settings = Settings(env=env, frontend_base_url=base_url)
    with caplog.at_level(logging.WARNING, logger="oc8.main"):
        warn_about_unreachable_links(settings)

    records = [r for r in caplog.records if r.name == "oc8.main"]
    assert bool(records) is warned, [r.getMessage() for r in records]
    if warned:
        assert "OC8_FRONTEND_BASE_URL" in records[0].getMessage()


async def test_app_starts_with_otel_console(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    s = config.get_settings()
    monkeypatch.setattr(s, "otel_enabled", True, raising=False)
    monkeypatch.setattr(s, "otel_exporter", "console", raising=False)
    monkeypatch.setattr(s, "otel_metrics_enabled", False, raising=False)
    app = create_app(s)
    async with LifespanManager(app):
        pass  # enabling observability must not break startup
    from oc8.observability import shutdown_observability

    shutdown_observability()


@pytest.mark.parametrize("names", ["old", "http", "http/dup"])
async def test_a_trace_of_a_request_has_no_query_string(
    monkeypatch: pytest.MonkeyPatch, names: str
) -> None:
    """What somebody searches for is there, and the collector is another's to read."""
    import httpx
    from opentelemetry import trace
    from opentelemetry.instrumentation._semconv import _OpenTelemetrySemanticConventionStability
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from oc8 import config

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", names)
    monkeypatch.setattr(_OpenTelemetrySemanticConventionStability, "_initialized", False)
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    settings = config.get_settings()
    monkeypatch.setattr(settings, "otel_enabled", True, raising=False)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/health", "/api/v1/world/search", "/api/v1/webhooks/divorce/x"):
            await client.get(f"{path}?q=divorce&ref=x")
        with contextlib.suppress(Exception):
            # There is no database.
            await client.post("/api/v1/webhooks/divorce", json={})
    spans = exporter.get_finished_spans()
    said = [f"{span.name} {dict(span.attributes or {})}" for span in spans]
    assert any("/api/v1/world/search" in one for one in said)
    assert any("/api/v1/webhooks/***" in one for one in said)
    assert not any("divorce" in one or "ref=" in one for one in said), said


@pytest.mark.parametrize("names", ["old", "http", "http/dup"])
async def test_a_trace_of_a_request_to_another_system_has_no_secret(
    monkeypatch: pytest.MonkeyPatch, names: str
) -> None:
    """Telegram has the bot's token in the path, others a key in the query string."""
    import httpx
    from opentelemetry.instrumentation._semconv import _OpenTelemetrySemanticConventionStability
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from oc8 import observability
    from oc8.config import Settings

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", names)
    monkeypatch.setattr(_OpenTelemetrySemanticConventionStability, "_initialized", False)
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(observability, "_build_span_exporter", lambda _: exporter)
    monkeypatch.setattr(
        "opentelemetry.sdk.trace.export.BatchSpanProcessor", lambda one: SimpleSpanProcessor(one)
    )

    async def answers(_: object, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    # A test before this one may have left it on, with a provider of its own.
    if HTTPXClientInstrumentor().is_instrumented_by_opentelemetry:
        HTTPXClientInstrumentor().uninstrument()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answers)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *_: httpx.Response(200))
    observability.setup_observability(
        Settings(otel_enabled=True, otel_exporter="console", otel_metrics_enabled=False)
    )
    urls = (
        "https://api.telegram.org/bot12:SECRET/getMe?key=SECRET",
        "https://discord.com/api/webhooks/12/SECRET",
        "https://api.example.com/v1/things?key=SECRET",
    )
    try:
        async with httpx.AsyncClient() as client:
            for url in urls:
                await client.get(url)
        with httpx.Client() as plain:
            for url in urls:
                plain.get(url)  # noqa: ASYNC212 - it answers at once
    finally:
        HTTPXClientInstrumentor().uninstrument()
        observability.shutdown_observability()
    said = [f"{span.name} {dict(span.attributes or {})}" for span in exporter.get_finished_spans()]
    assert len(said) == 6 and not any("SECRET" in one for one in said), said
    for seen in ("telegram.org/bot***/getMe", "/api/webhooks/***", "example.com/v1/things"):
        assert sum(seen in one for one in said) == 2
