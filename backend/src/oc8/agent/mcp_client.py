"""MCP tool client — opens a stdio session to an MCP server for the duration of
an agent run, exposes its tools as neutral schemas, and invokes them."""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from importlib.metadata import version as _pkg_version
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, cast

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

from oc8.agent.http_tools import BLOCKED_MESSAGE, HttpLogin, HttpToolSession, guarded_ip
from oc8.agent.run_files import (
    FilePath,
    FileReferenceError,
    current_run_files,
    encode_file_paths,
    file_paths,
    model_schema,
    render_content,
    resolve_file_arguments,
)
from oc8.config import get_settings
from oc8.modelrouter.types import NeutralTool
from oc8.net.outbound import USER_AGENT, OutboundBlocked

if TYPE_CHECKING:
    from typing import TextIO

#: How long one request to a tool server may take before it is a failed tool
#: call rather than a hung run. THE FAILURE: the SDK's default is None, i.e.
#: wait for ever (verified against the installed mcp 1.28.1 --
#: `ClientSession(read, write)` and `call_tool(name, args)` both default
#: `read_timeout_seconds` to None). A tool server that stops answering therefore
#: hung the whole in-process agent loop, and after 2026-08-02 that is no longer
#: survivable: the worker renews its queue claim and its database heartbeat for
#: as long as its handler runs, and both of those reports are HONEST here -- the
#: task really is alive, it is simply never going to finish. So neither decider
#: fires, the run stays `running` for ever, its agent stays busy for ever, and
#: because the worker awaits its handler inline, that worker takes no further
#: work either. The five-minute reclaim used to close the row (never the wedge);
#: this closes the wedge, which is the half that was never covered.
#:
#: Generous on purpose -- a real tool call reaches a CRM over the network, and
#: the point is to bound a hang, not to hurry work. It matches the model call's
#: own allowance (modelrouter.streaming, httpx timeout=180) so one step of the
#: loop has one order of magnitude, and `agent_max_steps` then bounds the run.
#: The engine already turns a raising tool call into "ERROR: ..." for the model,
#: so a timeout costs one step and the agent can say what it could not reach.
MCP_REQUEST_TIMEOUT_SECONDS = 180.0

logger = logging.getLogger(__name__)

#: Which major of the SDK is actually installed here -- see `_read_timeout`.
try:
    _MCP_MAJOR = int(_pkg_version("mcp").split(".")[0])
except Exception:  # pragma: no cover - a missing dist would break the import anyway
    _MCP_MAJOR = 1

# Only these host vars are forwarded to an MCP server subprocess. The full host
# environment is deliberately NOT passed so provider keys and DB credentials never
# leak into a (possibly third-party) tool server. `SSL_CERT_FILE`/`SSL_CERT_DIR`
# are paths, not secrets: the trust store an operator points core at (a private
# CA) is the tools' trust store too -- for every tool server, so it must be
# the system bundle plus that CA, never the CA alone (docs/DEPLOY.md).
# `UV_TOOL_DIR` is a path too: where the backend image keeps the bridges it
# preinstalls (Dockerfile.backend), so `uv tool run` starts them from there
# instead of resolving them again.
_SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "SYSTEMROOT",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "UV_TOOL_DIR",
)

#: Ships with oc8 core -- its sitecustomize.py gives every MCP subprocess a
#: real `oc8/<version>` User-Agent for outbound HTTP (odoo_mcp's raw urllib
#: calls today, any future tool pack's), instead of Python's bare
#: `Python-urllib/<pyver>` default. A server sitting behind a WAF (Cloudflare,
#: etc.) can then allowlist oc8 by name rather than by IP, or block the
#: generic default outright. Python's `site` module imports `sitecustomize`
#: automatically for every interpreter start as long as this directory is on
#: PYTHONPATH -- true even for a `uv tool run <pkg>` console-script
#: entrypoint, confirmed live against the real odoo_mcp subprocess
#: (2026-09-02). This is core, not plugin, code: it patches Python's own
#: urllib default, not any one vendor's behaviour, so it belongs here rather
#: than under a specific capa's setup.
_SITECUSTOMIZE_DIR = str(Path(__file__).resolve().parent / "_mcp_sitecustomize")


def _safe_env(overrides: dict[str, str] | None) -> dict[str, str]:
    # An empty value is left out: an empty SSL_CERT_FILE would make OpenSSL
    # load no file at all instead of the system store.
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if os.environ.get(k)}
    # Workspace/config for the demo servers, but never secrets.
    env.update({k: v for k, v in os.environ.items() if k.startswith("OC8_MCP_")})
    env.update(overrides or {})
    env["OC8_USER_AGENT"] = USER_AGENT
    # After the overrides: a tool server that checks addresses itself follows
    # the operator's list, which a connection's own env must not widen.
    env["OC8_OUTBOUND_ALLOWED_PRIVATE"] = get_settings().outbound_allowed_private
    # Prepended, not overwritten: a plugin (microsoft365, google_workspace)
    # may already need its own PYTHONPATH entry for its bridge package
    # (tool_pack.toml's env.PYTHONPATH) -- both must stay importable.
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        os.pathsep.join([_SITECUSTOMIZE_DIR, existing_pythonpath])
        if existing_pythonpath
        else _SITECUSTOMIZE_DIR
    )
    return env


def _origin2(url: httpx2.URL) -> tuple[str, str, int | None]:
    return (url.scheme, url.host, url.port)


class _GuardedMcpTransport(httpx2.AsyncBaseTransport):
    """The transport of a remote MCP server's client. The SDK speaks httpx2
    and follows redirects itself; every request it sends, each redirect hop
    included, comes through here, so each one is

    - checked by the outbound guard and connected to exactly the address
      that was checked (the URL host is swapped for that IP; the Host header
      and the TLS server name stay the real name, so certificates are still
      verified against it): no second DNS answer at connect time;
    - stripped of the connection's own headers (a custom API-key header
      httpx2 would carry along; it drops only `Authorization`) when it goes
      to another origin than the configured server.
    """

    def __init__(self, server_url: str, own_headers: frozenset[str]) -> None:
        self._origin = _origin2(httpx2.URL(server_url))
        self._own_headers = own_headers
        self._inner = httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        ip = await guarded_ip(str(request.url))
        url = request.url
        headers = httpx2.Headers(request.headers)
        if _origin2(url) != self._origin:
            for name in self._own_headers:
                headers.pop(name, None)
        headers["Host"] = url.host if url.port is None else f"{url.host}:{url.port}"
        pinned = httpx2.Request(
            request.method,
            url.copy_with(host=ip),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": url.host},
        )
        return await self._inner.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _blocked_in(exc: BaseException) -> OutboundBlocked | None:
    """The `OutboundBlocked` inside `exc`: the SDK runs the transport in a
    task group, so a refused hop arrives wrapped in an exception group."""
    if isinstance(exc, OutboundBlocked):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            found = _blocked_in(inner)
            if found is not None:
                return found
    cause = exc.__cause__ or exc.__context__
    if isinstance(cause, OutboundBlocked):
        return cause
    return None


def _read_timeout(seconds: float) -> Any:
    """The request timeout in whatever type the installed SDK adds to its clock.

    mcp 1.x stores this and calls `.total_seconds()` on it, so it needs a
    `timedelta`. mcp 2.x adds it to a monotonic reading directly, so it needs a
    float, and a `timedelta` raises `unsupported operand type(s) for +: 'float'
    and 'datetime.timedelta'` on the FIRST request -- which is `initialize`, so
    the session never opens and the agent is handed no tools at all.

    THIS IS UNTESTABLE FROM THE SUITE, and that is the point of the shim rather
    than a fix for one major: the lockfile resolves mcp 1.28.1, the container
    image resolves 2.0.0 (measured 2026-08-02), because the dependency is pinned
    open. So the tests run one major and production runs the other, and only a
    live run can tell them apart. It took one: Nora answered "ohne Zugriff auf
    die Odoo-CRM-Schnittstelle", `tool_routes` was empty, and the connection
    test reported that TypeError verbatim.

    `_schema_of` below carries the same scar from the same open pin -- the
    `inputSchema` -> `input_schema` rename in 2.0, found the same way. Two is a
    pattern: either pin the major, or keep writing these.
    """
    return seconds if _MCP_MAJOR >= 2 else dt.timedelta(seconds=seconds)


class McpServerStartupError(RuntimeError):
    """A stdio MCP server failed to come up, with the reason it printed."""


#: What a server may put into the `_meta` of a failed tool result, with the
#: value true: the call provably changed nothing. Without it the outcome counts
#: as unknown; what the error text says is never read for this.
NOTHING_CHANGED_META = "ai.oc8/nothing-changed"
#: Likewise: the call was refused, and would be again. Without it the server may just
#: not have come to an answer.
REFUSED_META = "ai.oc8/refused"


class McpToolError(RuntimeError):
    """Protocol-level tool failure (`CallToolResult.is_error`).
    `nothing_changed`: the call provably had no effect. `refused`: it is an answer, not
    a system that was away or too slow."""

    def __init__(
        self, message: str, *, nothing_changed: bool = False, refused: bool = False
    ) -> None:
        super().__init__(message)
        self.nothing_changed = nothing_changed
        self.refused = refused


#: `package.module.SomeError: message` -- a raised exception with its origin,
#: as opposed to the bare `Error: ...` a program prints on its way out.
_QUALIFIED_EXCEPTION = re.compile(r"^[A-Za-z_][\w.]*\.[A-Z]\w*(Error|Exception|Fault):\s+\S")


class _StderrTail:
    """Captures an MCP server's stderr so its last words can be reported.

    `stdio_client` writes the child's stderr to whatever it is handed and
    defaults to ours -- so the reason a server refused to start reached the
    container log and nowhere else.

    A REAL temporary file, not an in-memory object: the SDK hands this straight
    to `subprocess` as the child's stderr, which needs a file descriptor, so a
    duck-typed sink fails with `'_StderrTail' object has no attribute 'fileno'`.
    It is unlinked at creation and closed with the session, so nothing survives
    on disk.
    """

    #: A server that dies mid-traceback must not be able to make us read a
    #: large file into memory to find one sentence.
    _TAIL_BYTES = 8192

    def __init__(self) -> None:
        self._file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")

    def fileno(self) -> int:
        return self._file.fileno()

    def tee_to_log(self, *, connection: str) -> None:
        """Copy what the server said into our own log as well.

        Capturing alone was a regression: the first version of this class took
        the child's stderr away from the container log to put one line on the
        screen, and the full traceback -- the thing you actually debug with --
        stopped existing anywhere. One summarised line for the operator, the
        whole thing for whoever has to diagnose it.
        """
        try:
            self._file.flush()
            self._file.seek(0)
            captured = self._file.read()
        except (OSError, ValueError):
            return
        if captured.strip():
            logger.warning("mcp server %s stderr:\n%s", connection, captured[-8000:])

    def write(self, text: str) -> int:
        return self._file.write(text)

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def last_meaningful_line(self) -> str:
        """The most useful single line for an operator, or "".

        THE RULE: prefer the FIRST fully-qualified exception line, because
        Python prints a chained traceback cause-before-effect. Taking the last
        line instead -- which this did at first -- reported Odoo's
        `MCPSystemError: Unexpected error: unhandled errors in a TaskGroup
        (1 sub-exception)` while the line that actually helps,
        `OdooConnectionError: Authentication failed: Username/password
        authentication failed`, sat six lines above it.

        "Fully qualified" is the discriminator: a real cause arrives as
        `package.module.SomeError: message`, whereas the generic wrappers a
        server prints on its way out are bare (`Error: ...`). Falls back to the
        last non-frame line when nothing matches, which covers servers that
        just print a sentence and exit.
        """
        try:
            self._file.flush()
            self._file.seek(0, os.SEEK_END)
            size = self._file.tell()
            self._file.seek(max(0, size - self._TAIL_BYTES))
            captured = self._file.read()
        except (OSError, ValueError):  # already closed, or not seekable
            return ""

        # ExceptionGroup output prefixes its members with `|`; strip that
        # before matching, or every line inside a group looks like noise.
        lines = [line.strip().lstrip("|+-").strip() for line in captured.splitlines()]

        for line in lines:
            if _QUALIFIED_EXCEPTION.match(line):
                return line[:300]

        for line in reversed(lines):
            if not line or line.startswith(('File "', "Traceback")):
                continue
            return line[:300]
        return ""


_ANNOTATION_KEYS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def _annotations_of(tool: Any) -> dict[str, Any] | None:
    raw = getattr(tool, "annotations", None)
    if raw is None:
        return None
    out: dict[str, Any] = {}
    for key in _ANNOTATION_KEYS:
        val = raw.get(key) if isinstance(raw, dict) else getattr(raw, key, None)
        if val is not None:
            out[key] = bool(val)
    return out or None


def _schema_of(tool: Any) -> dict[str, Any]:
    """A tool's parameter schema, whichever major of the MCP SDK is installed.

    The wire field is `inputSchema` in both, but the Python attribute was renamed
    to `input_schema` in mcp 2.0 -- and an open `mcp>=1.2` pulled that in on a
    routine image rebuild. Every tool call then died with an AttributeError that
    named the SDK, not the cause, so the whole integration looked broken.
    """
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    return schema or {"type": "object", "properties": {}}


async def _list_resources(session: ClientSession) -> list[dict[str, str]]:
    """Names and descriptions. A server with no resources, or an older SDK, lists none."""
    list_resources = getattr(session, "list_resources", None)
    if list_resources is None:
        return []
    try:
        listed = await list_resources()
    except Exception:
        return []
    out: list[dict[str, str]] = []
    for resource in getattr(listed, "resources", []) or []:
        uri = getattr(resource, "uri", None)
        if uri is None:
            continue
        out.append(
            {
                "uri": str(uri),
                "name": str(getattr(resource, "name", "") or ""),
                "description": str(getattr(resource, "description", "") or ""),
            }
        )
    return out


async def _list_prompt_names(session: ClientSession) -> list[str]:
    list_prompts = getattr(session, "list_prompts", None)
    if list_prompts is None:
        return []
    try:
        listed = await list_prompts()
    except Exception:
        return []
    return [
        str(prompt.name)
        for prompt in (getattr(listed, "prompts", []) or [])
        if getattr(prompt, "name", None)
    ]


class McpSession:
    def __init__(
        self,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        *,
        transport: str = "stdio",
        server_url: str = "",
        headers: dict[str, str] | None = None,
        timeout_s: float | None = None,
        on_step: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._transport = transport
        self._server_url = server_url
        self._headers = dict(headers or {})
        self._params = (
            StdioServerParameters(command=command, args=args, env=_safe_env(env))
            if transport == "stdio"
            else None
        )
        self._stack = AsyncExitStack()
        self._session: ClientSession | None = None
        self._timeout_s = MCP_REQUEST_TIMEOUT_SECONDS if timeout_s is None else timeout_s
        self.tools: list[NeutralTool] = []
        #: Where each tool takes a run file (oc8.agent.run_files).
        self._file_paths: dict[str, list[FilePath]] = {}
        self.resources: list[dict[str, str]] = []
        self.prompt_names: list[str] = []
        self._errlog = _StderrTail()
        # Only "Test connection" passes this -- every other caller (the agent
        # pool, the isolated runtime's tool gateway) launches sessions by the
        # dozen and has no per-step UI waiting on them, so it stays optional
        # and costs them nothing.
        self._on_step = on_step

    async def __aenter__(self) -> McpSession:
        try:
            if self._on_step is not None:
                await self._on_step("spawn")
            if self._transport == "http":
                # Refuse a blocked server before anything is opened; the
                # transport then checks and pins every request, redirect
                # hops included. The client is otherwise what the SDK's
                # `create_mcp_http_client` builds (redirects on, its
                # default timeouts when none is set).
                await guarded_ip(self._server_url)
                http_client = await self._stack.enter_async_context(
                    httpx2.AsyncClient(
                        headers=self._headers or None,
                        timeout=(
                            httpx2.Timeout(self._timeout_s)
                            if self._timeout_s
                            else httpx2.Timeout(
                                MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT
                            )
                        ),
                        follow_redirects=True,
                        transport=_GuardedMcpTransport(
                            self._server_url, frozenset(k.lower() for k in self._headers)
                        ),
                    )
                )
                read, write = await self._stack.enter_async_context(
                    streamable_http_client(
                        self._server_url,
                        http_client=http_client,
                    )
                )
            else:
                read, write = await self._stack.enter_async_context(
                    # Capture the server's stderr instead of letting it default to
                    # ours. When a stdio server dies during start-up the SDK raises
                    # a transport-level error -- "Connection closed" -- which says
                    # nothing about WHY. The reason is on the child's stderr, and
                    # without this it reached the operator's screen not at all: an
                    # Odoo connection refused with a precise `403: MCP Server is
                    # disabled globally` was shown as "Connection closed", and read
                    # as a credentials problem.
                    # cast: the parameter is typed `TextIO`, but the SDK only ever
                    # writes and flushes it, which is all `_StderrTail` implements.
                    stdio_client(self._params, errlog=cast("TextIO", self._errlog))
                )
            # The session default, so it covers the handshake too: `initialize` and
            # `list_tools` are requests like any other, and a server that never
            # answers the first of them hung the run before it had done anything.
            self._session = await self._stack.enter_async_context(
                ClientSession(read, write, read_timeout_seconds=_read_timeout(self._timeout_s))
            )
            await self._session.initialize()
            if self._on_step is not None:
                await self._on_step("handshake")
            listed = await self._session.list_tools()
            if self._on_step is not None:
                await self._on_step("list_tools")
        except BaseException as exc:
            # A server that never answers `initialize` raises here -- but the
            # subprocess and session are already pushed onto the stack, and
            # __aexit__ is never called when __aenter__ raises. Without this,
            # that child process leaks for as long as it keeps running.
            try:
                await self._stack.aclose()
            except BaseException as close_exc:
                # A refused remote MCP hop surfaces here, wrapped in the SDK's
                # task-group error: hand the caller the plain refusal.
                if self._transport == "http" and _blocked_in(close_exc) is not None:
                    self._errlog.close()
                    raise OutboundBlocked(BLOCKED_MESSAGE) from close_exc
                raise
            reason = self._errlog.last_meaningful_line() if self._transport == "stdio" else ""
            if self._transport == "stdio":
                self._errlog.tee_to_log(connection=self._params.command)  # type: ignore[union-attr]
            self._errlog.close()
            blocked = _blocked_in(exc) if self._transport == "http" else None
            if blocked is not None and blocked is not exc:
                raise OutboundBlocked(BLOCKED_MESSAGE) from exc
            if reason and isinstance(exc, Exception):
                raise McpServerStartupError(f"{exc or type(exc).__name__}: {reason}") from exc
            raise
        self._file_paths = {
            t.name: paths for t in listed.tools if (paths := file_paths(_schema_of(t)))
        }
        self.tools = [
            NeutralTool(
                name=t.name,
                description=t.description or "",
                parameters=model_schema(_schema_of(t)),
                annotations=_annotations_of(t),
                file_arguments=encode_file_paths(self._file_paths.get(t.name, [])),
            )
            for t in listed.tools
        ]
        self.resources = await _list_resources(self._session)
        self.prompt_names = await _list_prompt_names(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self._stack.aclose()
        finally:
            # The stderr capture outlives the subprocess by design (its last
            # words are read after the pipe closes), so it is this object's to
            # release -- and a long-lived pool holds many sessions.
            self._errlog.close()

    async def ping(self) -> None:
        """A round trip on the open session: whether a warm session kept from
        an earlier run still answers (oc8.agent.mcp_warm)."""
        if self._session is None:
            raise RuntimeError("MCP session not started")
        await self._session.send_ping()

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if self._session is None:
            raise RuntimeError("MCP session not started")
        try:
            arguments = await resolve_file_arguments(
                arguments, self._file_paths.get(name, []), current_run_files()
            )
        except FileReferenceError as exc:
            raise McpToolError(str(exc), nothing_changed=True) from None  # never sent
        try:
            result = await self._session.call_tool(name, arguments, allow_input_required=True)
        except TypeError as exc:
            if "allow_input_required" not in str(exc):
                raise
            result = await self._session.call_tool(name, arguments)
        from oc8.agent.elicitation import ElicitationNeeded, elicitation_message

        question = elicitation_message(result)
        if question is not None:
            raise ElicitationNeeded(question)
        # Binary content becomes a file of the run; the model reads a reference.
        text = await render_content(list(result.content)) or "(no output)"
        # The MCP protocol marks a tool-level failure (the server ran the
        # tool, the tool itself rejected the call -- e.g. Odoo refusing an
        # unknown field) via `is_error`, not an exception; call_tool() never
        # raises for this. Every caller of Toolset.call() already treats an
        # exception here as the tool failing (`except Exception as exc:
        # output = f"ERROR: {exc}"` in engine.py/internal_agent.py), so
        # without this check that convention silently never fired for a real
        # protocol-level tool error -- PostToolUseFailure never dispatched,
        # and the department cache (oc8.agent.cache_flow) had no signal to
        # avoid replaying the failing request. Live-observed 2026-08-26.
        if result.is_error:
            meta = getattr(result, "meta", None)
            says = meta if isinstance(meta, dict) else {}
            raise McpToolError(
                text,
                nothing_changed=says.get(NOTHING_CHANGED_META) is True,
                refused=says.get(REFUSED_META) is True,
            )
        return text

    async def read_resource(self, uri: str) -> str:
        """The body of one resource. Listing never includes this."""
        if self._session is None:
            raise RuntimeError("MCP session not started")
        result = await self._session.read_resource(uri)
        parts: list[str] = []
        for block in getattr(result, "contents", []) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text:
                parts.append(text)
        return "\n".join(parts) if parts else "(no output)"


def resolve_auth_header(cfg: dict[str, Any], env: dict[str, str]) -> dict[str, str]:
    """The single optional auth header a remote-MCP or manual-HTTP connection
    may declare (`cfg["auth_header_name"]`), resolved to its live value out
    of `env` -- the same place a stdio connection's env vars are resolved,
    since `resolve_mcp_env` (agent/mcp_env.py) already turned the declared
    `secret_env` entry into a plain value under that same header name."""
    header_name = str(cfg.get("auth_header_name", ""))
    if not header_name or header_name not in env:
        return {}
    return {header_name: env[header_name]}


async def open_tool_session(
    *,
    transport: str,
    command: str = "",
    args: list[str] | None = None,
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float | None = None,
    on_step: Callable[[str], Awaitable[None]] | None = None,
) -> McpSession | HttpToolSession:
    """The single place that knows which session class a connection's
    transport needs -- every caller that used to construct `McpSession`
    directly calls this instead, so the branch is not repeated at each of
    them. Returns an UNENTERED session; this is a plain async function, not
    an async context manager, so callers write
    `tool_session = await open_tool_session(...)` then
    `async with tool_session as session:`.

    `on_step` is not accepted by `manual_http`: `HttpToolSession.__aenter__`
    does no network I/O at all (its tools are declared in config, not
    discovered), so there is no spawn/handshake/list_tools progression for
    it to report -- "Test connection" still gets a final result line, just
    not the three that precede it."""
    if transport == "manual_http":
        return HttpToolSession(
            server_url, list(http_tools or []), headers=headers, timeout_s=timeout_s, login=login
        )
    if transport == "http":
        return McpSession(
            "",
            [],
            env,
            transport="http",
            server_url=server_url,
            headers=headers,
            timeout_s=timeout_s,
            on_step=on_step,
        )
    if transport == "stdio":
        return McpSession(command, args or [], env, timeout_s=timeout_s, on_step=on_step)
    raise ValueError(f"unsupported transport {transport!r}")
