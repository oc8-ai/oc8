"""FastAPI application factory for the oc8 control plane."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from oc8 import __version__
from oc8.config import Settings, get_settings
from oc8.copilot.agent_templates import collect_edition_templates
from oc8.credentials.errors import InvalidAccessList, UnknownOption
from oc8.credentials.service import (
    DuplicateRoutingValue,
    IncompleteCredential,
    UrlWithoutScheme,
)
from oc8.data_rights.systems import SystemNameTaken
from oc8.db.engine import dispose_engine
from oc8.edition import EditionExtension
from oc8.edition.runtime import (
    COMMUNITY_RUNTIME_COMPOSITION,
    EditionRuntimeComposition,
    RuntimeComposition,
)
from oc8.i18n.catalog import collect_edition_catalog_dirs
from oc8.tenants.activity import TenantInactive

logger = logging.getLogger(__name__)


def warn_about_unreachable_links(settings: Settings) -> None:
    """Say so, once, when every mailed link would point at localhost.

    `frontend_base_url` is what the password-reset and email-confirmation
    mails are built from (`api/v1/auth.py`). Its default is
    `http://localhost:8080`, which is right for a laptop and wrong for every
    deployment behind a real domain -- and getting it wrong fails SILENTLY in
    the worst possible way: the send succeeds, the endpoint answers "check
    your inbox", and the person receives a mail whose link goes nowhere from
    their machine. Nothing raises, nothing 500s, and the only person who could
    notice is the one who cannot log in.

    A warning and not a refusal: `env == "dev"` is exempt outright, and a
    genuinely local self-hosted instance reached at localhost is a real
    deployment, not a mistake. One line at startup is what an operator needs
    to connect "my users say the link is broken" to the setting that caused it.
    """
    if settings.is_dev:
        return
    if "localhost" not in settings.frontend_base_url:
        return
    logger.warning(
        "OC8_FRONTEND_BASE_URL is %s: every password-reset and email-confirmation "
        "link this instance mails will point at localhost, which is unreachable "
        "for anybody reading that mail elsewhere. Set it to the URL this "
        "workspace is actually opened at. (Ignore this if localhost is correct here.)",
        settings.frontend_base_url,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    from oc8.observability import setup_observability, shutdown_observability
    from oc8.observability.logs import setup_logging

    # FIRST, before anything else can have something to say: uvicorn configures
    # its own loggers but leaves root without a handler, so until this runs every
    # warning from oc8.* is discarded.
    setup_logging(get_settings())
    setup_observability(get_settings())
    # ...and immediately after, because a warning emitted before setup_logging
    # would be discarded exactly like the ones that motivated that call.
    warn_about_unreachable_links(get_settings())

    # Hook registries are per-tenant now (see oc8.hooks.registry.get_hook_registry)
    # and declare their core points lazily on first access -- there is no single
    # global registry to seed at startup.
    from oc8.events.dispatcher import get_dispatcher
    from oc8.realtime.manager import ConnectionManager
    from oc8.triggers.handler import handle_inbound_event

    get_dispatcher().register("github", "*", handle_inbound_event)
    app.state.realtime_manager = ConnectionManager(get_settings().redis_url)
    try:
        yield
    finally:
        await app.state.realtime_manager.close()
        # A warm-up still opening must not outlive the loop it runs on. The
        # pool itself is per process, not per app: its idle sessions go with
        # the process (a test app per request must not close them).
        from oc8.agent import mcp_warmup

        await mcp_warmup.cancel_all()
        # Before the pool goes away, what is still in the background: decisions' usage and
        # audit writes (Auto), pushes and messages of what was just stored, and sign-ins
        # being renewed, for longer than the provider may take to answer. All at the same
        # time: whoever stops the process does not wait for long.
        from oc8.decide import service as decide_service
        from oc8.notifications import service as notifications
        from oc8.oauth import tokens

        end = time.monotonic() + tokens.BUSY_AFTER_S
        await asyncio.gather(
            decide_service.wait_for_recordings(
                within_s=decide_service.SHUTDOWN_RECORDING_TIMEOUT_S
            ),
            notifications.wait_for_deliveries(within_s=notifications.SHUTDOWN_DELIVERY_TIMEOUT_S),
            tokens.wait_for_renewals(within_s=tokens.BUSY_AFTER_S),
        )
        # One that a delivery began meanwhile.
        await tokens.wait_for_renewals(within_s=max(0, end - time.monotonic()))
        await dispose_engine()
        shutdown_observability()


def create_app(
    settings: Settings | None = None,
    edition_extensions: Sequence[EditionExtension] = (),
    runtime_composition: EditionRuntimeComposition = COMMUNITY_RUNTIME_COMPOSITION,
) -> FastAPI:
    settings = settings or get_settings()
    # Edition tools ride on the runtime composition so the request scope below
    # activates them with the composition's per-tenant entitlements. Building
    # it validates the names: a tool shadowing a control tool stops startup
    # here. The worker must be given the same composition by the entry point.
    edition_tools = [tool for ext in edition_extensions for tool in ext.tools()]
    if edition_tools:
        if not isinstance(runtime_composition, RuntimeComposition):
            raise TypeError(
                "edition extensions contribute tools, but the runtime composition "
                f"{type(runtime_composition).__name__} cannot carry them"
            )
        runtime_composition = runtime_composition.with_tools(edition_tools)
    app = FastAPI(
        title="oc8 control plane",
        version=__version__,
        lifespan=lifespan,
    )
    # The publish gate of agent tests. Registered with the app rather than at
    # import, so a test that empties the hook registry gets it back with the
    # next app; `register_test_gate` is idempotent, since the registry refuses
    # a second registration of a name. The worker registers it the same way
    # (`oc8.runtime.worker.run_worker`): every process that publishes has it.
    from oc8.agent_tests.gate import register_test_gate

    register_test_gate()
    # Agent ideas editions contribute (GET /copilot/agent-ideas reads them).
    app.state.agent_templates = collect_edition_templates(edition_extensions)
    # UI catalogs editions ship (GET /i18n/core merges them under core's).
    app.state.i18n_catalog_dirs = collect_edition_catalog_dirs(edition_extensions)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # A 429's wait (`Retry-After`) is not a CORS-safelisted header: the
        # browser shows it to a page on another origin only when exposed.
        expose_headers=["Retry-After"],
    )

    @app.middleware("http")
    async def activate_edition_runtime(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Scope optional edition ports to the complete request execution."""
        with runtime_composition.activate():
            return await call_next(request)

    @app.middleware("http")
    async def keep_the_map_out_of_caches(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Names of customers and colleagues and members' own mails are not left on a disk
        after signing out. Here, and not at each route, so that refusals and errors have it too."""
        response = await call_next(request)
        if request.url.path.startswith(("/api/v1/world/", "/api/v1/directory")):
            response.headers["Cache-Control"] = "no-store"
        return response

    if settings.otel_enabled:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        from oc8.observability import mask_url

        FastAPIInstrumentor.instrument_app(app, server_request_hook=mask_url)

    @app.exception_handler(TenantInactive)
    async def tenant_inactive(request: Request, exc: TenantInactive) -> JSONResponse:
        """`enqueue_run` refuses an organisation that may not run; every API
        route that starts a run answers the same way without its own check."""
        return JSONResponse(status_code=403, content={"detail": "tenant_inactive"})

    @app.exception_handler(IncompleteCredential)
    async def credential_incomplete(request: Request, exc: IncompleteCredential) -> JSONResponse:
        """A login saved without a required field: the same 422 from every
        route that creates or edits one, naming the missing field keys."""
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "credential_incomplete", "missing": exc.missing}},
        )

    @app.exception_handler(DuplicateRoutingValue)
    async def credential_routing_duplicate(
        request: Request, exc: DuplicateRoutingValue
    ) -> JSONResponse:
        """A login whose routing value another organisation login of its type
        already has: the same 409 from every route that creates or edits
        one, naming the field key."""
        return JSONResponse(
            status_code=409,
            content={"detail": {"code": "credential_routing_duplicate", "field": exc.field}},
        )

    @app.exception_handler(SystemNameTaken)
    async def system_name_taken(request: Request, exc: SystemNameTaken) -> JSONResponse:
        """A connection given the name of a system with data releases, or one
        that rules still use for another system: the same 409 from every route
        that names one, by hand or through a capa."""
        return JSONResponse(status_code=409, content=exc.body())

    @app.exception_handler(UrlWithoutScheme)
    async def credential_url_scheme(request: Request, exc: UrlWithoutScheme) -> JSONResponse:
        """A login whose address lacks https://: the same 422 from every route
        that creates or edits one, naming the field keys."""
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "credential_url_scheme", "fields": exc.fields}},
        )

    @app.exception_handler(UnknownOption)
    async def credential_select_option(request: Request, exc: UnknownOption) -> JSONResponse:
        """A login's select value that is not an option: the same 422 from
        every route that creates, edits or checks one."""
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "credential_select_option", "field": exc.field}},
        )

    @app.exception_handler(InvalidAccessList)
    async def credential_access_list(request: Request, exc: InvalidAccessList) -> JSONResponse:
        """A login's list of entries and levels that is not one: the same 422
        from every route that creates, edits or checks one."""
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "credential_access_list", "field": exc.field}},
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_failed(request: Request, exc: RequestValidationError) -> Response:
        """FastAPI's own 422, unless a deeply nested body cannot even be echoed
        back: then the same errors without their `input`, never a 500."""
        try:
            return await request_validation_exception_handler(request, exc)
        except RecursionError:
            errors = [
                {k: v for k, v in error.items() if k not in ("input", "ctx")}
                for error in exc.errors()
            ]
            return JSONResponse(status_code=422, content={"detail": errors})

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    from fastapi import Depends

    from oc8.api.deps import (
        deny_agent_principals,
        deny_totp_pending_principals,
        get_principal,
    )
    from oc8.api.v1 import api_router
    from oc8.api.v1.internal_agent import router as internal_agent_router

    # The operator API refuses agent tokens as a whole. The internal agent API is
    # mounted separately for exactly that reason: it is the ONE path under
    # /api/v1 an agent token may use, and it checks the token's run scope itself.
    # Guarding at the mount rather than per endpoint is deliberate -- the hole
    # this closes existed because nothing forced a new route to remember.
    app.include_router(internal_agent_router, prefix="/api/v1", tags=["internal"])
    app.include_router(
        api_router,
        prefix="/api/v1",
        dependencies=[
            Depends(deny_agent_principals),
            Depends(deny_totp_pending_principals),
        ],
    )

    # Editions are composed by their entry point, never discovered or imported
    # from Community. Their routers are authenticated operator routes and receive
    # the same principal denials at the mount boundary that `api_router` gets
    # above -- so a `totp:challenge` token (proves a password only, no second
    # factor yet) cannot reach an Enterprise route just because
    # `require_permission` there resolves authority from the DB and never itself
    # reads `principal.scopes`. Unlike the aggregate Community router, Enterprise
    # routers cannot inherit intentionally public routes, so there is no
    # fall-through to protect here.
    for extension in edition_extensions:
        for router in extension.routers():
            app.include_router(
                router,
                prefix="/api/v1",
                dependencies=[
                    Depends(deny_agent_principals),
                    Depends(deny_totp_pending_principals),
                    Depends(get_principal),
                ],
            )

    # Service-to-service edition routers (z.B. oc8-enterprises Tenant-
    # Provisioning-API) liegen NICHT unter /api/v1 und haben hier keine
    # Principal-Dependencies -- jeder verifiziert sein eigenes statisches
    # Service-Token-Credential intern, genau wie internal_agent_router sein
    # eigenes run-scoped Agent-Token verifiziert. Kein Prefix: der deployte
    # URL-Contract (fleet's HttpTenantProvisioner) ist {base_url}/admin/tenants,
    # nicht {base_url}/api/v1/admin/tenants.
    for extension in edition_extensions:
        for router in extension.service_routers():
            app.include_router(router)

    # Core's own service-to-service routes, mounted like an edition's: no
    # prefix, no principal, the service bearer checked by the router itself.
    from oc8.api.admin_tenants import router as admin_tenants_router

    app.include_router(admin_tenants_router, tags=["service"])

    from oc8.realtime.ws import router as realtime_router

    # No dependency here: this router is a WebSocket, which cannot carry an HTTP
    # dependency. It refuses agent tokens itself, where it already verifies one.
    app.include_router(realtime_router, prefix="/api/v1")

    # The LLM gateway an agent runtime points at (§8.7 R1). Mounted under /llm so
    # it cannot collide with the operator API and a reverse proxy can expose the
    # two separately -- an agent container needs this, and nothing else.
    from oc8.api.llm_gateway import router as llm_router

    app.include_router(llm_router, prefix="/llm", tags=["llm-gateway"])

    # The tool gateway an agent runtime uses as its one MCP server (§8.7 R2). Same
    # reasoning as /llm: an agent container needs this and nothing else, so it is
    # separable from the operator API at the proxy.
    from oc8.api.mcp_gateway import router as mcp_router

    app.include_router(mcp_router, prefix="/mcp", tags=["tool-gateway"])

    # The outward-facing MCP server: whoever holds a member's own API key
    # (Settings -> API keys) can reach the same Copilot capability surface
    # from outside oc8. Verified by its own bespoke auth dependency, never by
    # an operator session token, so it is mounted apart from /mcp for the
    # same reason /mcp is mounted apart from /api/v1.
    from oc8.api.mcp_external import router as mcp_external_router

    app.include_router(mcp_external_router, prefix="/mcp/external", tags=["external-mcp"])

    return app


app = create_app()
