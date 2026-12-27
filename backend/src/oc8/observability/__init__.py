"""OpenTelemetry setup — one helper, off by default, fully inert when disabled.

All `opentelemetry.*` imports are lazy (inside functions) so a disabled process
pays nothing. `get_tracer`/`get_meter` return the OTel API's no-op when no
provider is set, so instrumented call sites never need an `if enabled:` guard.
Setup failure is swallowed: telemetry must never take the app down.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from oc8.config import Settings
from oc8.observability.logs import redact

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter
    from opentelemetry.trace import Tracer

logger = logging.getLogger(__name__)

_INSTRUMENTATION_NAME = "oc8"
_providers_set = False


def get_tracer() -> Tracer:
    from opentelemetry import trace

    return trace.get_tracer(_INSTRUMENTATION_NAME)


def get_meter() -> Meter:
    from opentelemetry import metrics

    return metrics.get_meter(_INSTRUMENTATION_NAME)


# Metric instruments are created once per name and cached here. The cache
# holds a reference to whichever meter was active when a name was first
# used, so it MUST be cleared whenever the meter provider changes (see
# shutdown_observability) -- otherwise a later provider swap (e.g. between
# tests, or between "disabled" and "enabled") keeps emitting through a
# stale/no-op instrument forever.
_instruments: dict[str, Any] = {}


def _counter(name: str, unit: str = "1", desc: str = "") -> Any:
    inst = _instruments.get(name)
    if inst is None:
        inst = get_meter().create_counter(name, unit=unit, description=desc)
        _instruments[name] = inst
    return inst


def _histogram(name: str, unit: str, desc: str = "") -> Any:
    inst = _instruments.get(name)
    if inst is None:
        inst = get_meter().create_histogram(name, unit=unit, description=desc)
        _instruments[name] = inst
    return inst


def record_token_usage(*, provider: str, model: str, tokens_in: int, tokens_out: int) -> None:
    """Low-cardinality labels only (provider, model) -- never tenant_id/agent_id/run_id."""
    attrs = {"provider": provider, "model": model}
    _counter("oc8.tokens.in", desc="input tokens consumed").add(tokens_in, attrs)
    _counter("oc8.tokens.out", desc="output tokens produced").add(tokens_out, attrs)


def record_stale_signing_keys(*, host: str) -> None:
    """A token verified with signing keys past their cache lifetime, because
    refreshing them failed. Labelled by the key endpoint's host only."""
    _counter("oc8.signed_bearer.stale_keys", desc="verifications with stale signing keys").add(
        1, {"host": host}
    )


def record_model_latency(*, provider: str, model: str, ms: float) -> None:
    _histogram("oc8.model.latency", "ms", desc="model completion latency").record(
        ms, {"provider": provider, "model": model}
    )


def record_run_outcome(outcome: str) -> None:
    _counter("oc8.runs.total", desc="terminal run outcomes").add(1, {"outcome": outcome})


def record_tool_call(*, tool: str, decision: str) -> None:
    _counter("oc8.tool_calls.total", desc="tool call authorization decisions").add(
        1, {"tool": tool, "decision": decision}
    )


def record_mcp_limit(limit: int) -> None:
    """The adaptive limit of calls in flight a pooled MCP call started under
    (`oc8.agent.mcp_pool.AdaptiveLimit`). No labels: a connection or an
    identity would be unbounded cardinality."""
    _histogram("oc8.mcp.limit", "1", desc="adaptive MCP call limit at a call's start").record(limit)


def record_mcp_throttled(kind: str) -> None:
    """The far system throttled a pooled MCP call. `kind`: rate_limit,
    timeout or latency."""
    _counter("oc8.mcp.throttled", desc="throttled MCP calls").add(1, {"kind": kind})


def record_mcp_retry() -> None:
    """A throttled MCP read was sent again."""
    _counter("oc8.mcp.retries", desc="automatic retries of throttled MCP reads").add(1)


def record_tool_phases(phases: Mapping[str, int], *, path: Literal["isolated", "gateway"]) -> None:
    """Where one tool call's time went (`oc8.agent.harness.call_phases`):
    one point per phase, in ms. Labelled by the phase and the path only --
    a tool, a connection, an identity or a run would be unbounded
    cardinality, and none of them belongs in a metric."""
    hist = _histogram("oc8.tool.call.duration", "ms", desc="tool call time by phase")
    for phase, ms in phases.items():
        hist.record(ms, {"phase": phase, "path": path})


def record_mcp_session_open(*, ms: float, transport: str) -> None:
    """A pooled MCP session was opened: the handshake's time. Labelled by
    the transport only."""
    _histogram("oc8.mcp.session.open", "ms", desc="MCP session handshake time").record(
        ms, {"transport": transport}
    )


def record_mcp_session_reuse(*, transport: str) -> None:
    """A call ran on an MCP session that was already open."""
    _counter("oc8.mcp.session.reuse", desc="MCP calls on an already open session").add(
        1, {"transport": transport}
    )


def record_ingestion_job(status: str) -> None:
    _counter("oc8.ingestion.jobs", desc="ingestion job outcomes").add(1, {"status": status})


def record_budget_exceeded(kind: str) -> None:
    _counter("oc8.budget.exceeded", desc="budget threshold breaches").add(1, {"kind": kind})


def _http_signal_url(settings: Settings, signal: str) -> str:
    """OTLP/HTTP takes a full per-signal URL: base endpoint + /v1/<signal>."""
    return f"{settings.otel_exporter_otlp_endpoint.rstrip('/')}/v1/{signal}"


def _build_span_exporter(settings: Settings) -> Any:
    if settings.otel_exporter == "console":
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter

        return ConsoleSpanExporter()
    if settings.otel_exporter == "none":
        return None
    if settings.otel_exporter == "otlp_http":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter as HttpSpanExporter,
        )

        return HttpSpanExporter(endpoint=_http_signal_url(settings, "traces"))
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint)


def _build_metric_reader(settings: Settings) -> Any:
    from opentelemetry.sdk.metrics.export import (
        ConsoleMetricExporter,
        PeriodicExportingMetricReader,
    )

    if settings.otel_exporter == "console":
        return PeriodicExportingMetricReader(ConsoleMetricExporter())
    if settings.otel_exporter == "none":
        return None
    if settings.otel_exporter == "otlp_http":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter as HttpMetricExporter,
        )

        return PeriodicExportingMetricReader(
            HttpMetricExporter(endpoint=_http_signal_url(settings, "metrics"))
        )
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter

    return PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=settings.otel_exporter_otlp_endpoint)
    )


def mask_url(span: Any, _request: Any = None) -> None:
    """For the span of a request to oc8 or to another system. As in the log: no query
    string, which holds what somebody searches for, a session token or a key, and no
    secret of a path (`logs.redact`)."""
    if not span.is_recording():
        return
    for name in ("http.url", "http.target", "url.full", "url.path", "url.query"):
        if isinstance(said := span.attributes.get(name), str):
            kept = "" if name == "url.query" else redact(said.partition("?")[0])
            span.set_attribute(name, kept)


async def _mask_url(span: Any, request: Any) -> None:
    mask_url(span, request)


def setup_observability(settings: Settings) -> None:
    """Idempotent. Does nothing when otel_enabled is False."""
    global _providers_set
    if not settings.otel_enabled or _providers_set:
        return
    try:
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({SERVICE_NAME: settings.otel_service_name})
        tracer_provider = TracerProvider(resource=resource)
        span_exporter = _build_span_exporter(settings) if settings.otel_traces_enabled else None
        if span_exporter is not None:
            tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
        trace.set_tracer_provider(tracer_provider)

        if settings.otel_metrics_enabled:
            from opentelemetry.sdk.metrics import MeterProvider

            reader = _build_metric_reader(settings)
            meter_provider = MeterProvider(
                resource=resource, metric_readers=[reader] if reader is not None else []
            )
            metrics.set_meter_provider(meter_provider)

        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.instrumentation.logging import LoggingInstrumentor

        HTTPXClientInstrumentor().instrument(request_hook=mask_url, async_request_hook=_mask_url)
        LoggingInstrumentor().instrument(set_logging_format=True)

        _providers_set = True
        logger.info("observability enabled (exporter=%s)", settings.otel_exporter)
    except Exception as exc:
        logger.warning("observability setup failed, continuing disabled: %s", exc)


def shutdown_observability() -> None:
    global _providers_set
    # Always drop cached instruments, even when disabled: a call site may have
    # created a (no-op) instrument before setup ever ran, or a test may swap
    # in its own provider without going through setup_observability at all.
    # Either way, a stale cached instrument must not survive a provider swap.
    _instruments.clear()
    if not _providers_set:
        return
    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            shutdown()
    except Exception as exc:
        logger.warning("observability shutdown failed: %s", exc)
    finally:
        _providers_set = False
