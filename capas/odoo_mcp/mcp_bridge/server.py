"""The MCP server: it takes calls, hands them to the tools and words answers.

It answers `initialize` and `tools/list` without Odoo, so a wrong setting or an
Odoo that is down is told by the first call, in words, and not by a server that
does not start. The SDK runs every request as a task of its own; nothing here
makes one wait for another.
"""

from __future__ import annotations

import base64
import contextvars
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import mcp.types as types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError

from mcp_bridge import resources
from mcp_bridge.arguments import holds_half_characters
from mcp_bridge.attachments import FileAnswer
from mcp_bridge.backend import Backend
from mcp_bridge.config import BridgeConfig, from_env
from mcp_bridge.direct_backend import DirectBackend, Level, Policy
from mcp_bridge.errors import OdooError, OdooRecordMissing, WriteOutcomeUnknown
from mcp_bridge.module_backend import ModuleBackend
from mcp_bridge.tools import BY_NAME, TOOLS, checked_arguments

INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_UNEXPECTED = (
    "Something unexpected went wrong in the Odoo bridge. Nothing was changed in Odoo by this call."
)

#: What oc8 takes for a rate limit when it is in the text of an error (see
#: `_RATE_LIMIT_TEXT` in its `mcp_pool`). It then tells the agent to try again
#: and keeps only the beginning of the text.
_LIKE_A_RATE_LIMIT = re.compile(
    r"rate[ -]?limit|too many requests|throttl|try again later"
    r"|\b(?:status|http|error)(?:/\d(?:\.\d)?)?(?:[\s:=#-]*code)?[\s:=#-]*429\b"
    r"|\b429\b[\s:-]*too many"
    r"|\brate[ -]?quota",
    re.IGNORECASE,
)
_SOFT_HYPHEN = "\u00ad"

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _Trace:
    """Whether the current call may have changed something in Odoo."""

    changed: bool = False


_trace: contextvars.ContextVar[_Trace | None] = contextvars.ContextVar(
    "oc8_odoo_bridge_trace", default=None
)


#: In the `_meta` of a failed answer: this call provably changed nothing. A
#: caller that counts changes can then take the call back out of its count. It
#: is missing whenever that is not certain.
NOTHING_CHANGED = "ai.oc8/nothing-changed"


def _traced[B: Backend](cls: type[B]) -> type[B]:
    """`cls`, noting in the running call's `_Trace` whether a write went out."""

    class Traced(cls):  # type: ignore[misc, valid-type]
        async def call(
            self,
            model: str,
            method: str,
            args: list[Any],
            kwargs: dict[str, Any],
            *,
            write: bool,
            start_by: float | None = None,
        ) -> Any:
            trace = _trace.get()
            before = trace is not None and trace.changed
            if trace is not None and write:
                trace.changed = True
            try:
                return await super().call(
                    model, method, args, kwargs, write=write, start_by=start_by
                )
            except WriteOutcomeUnknown:
                raise
            except OdooError:
                if trace is not None:
                    trace.changed = before  # provably not carried out
                raise

    return Traced


_Module = _traced(ModuleBackend)
_Direct = _traced(DirectBackend)


class _NothingOpen:
    """The `Policy` of a direct connection for which no models are chosen."""

    def level(self, model: str) -> Level | None:
        return None

    def models(self) -> list[str]:
        return []

    def reason(self, model: str) -> str:
        return (
            f"Access denied: Model '{model}' is not open. Which models are, is set under the "
            "areas of the Odoo login in oc8."
        )


def _policy(config: BridgeConfig) -> Policy:
    """Nothing is open until `config.models` is evaluated."""
    return _NothingOpen()


class Bridge:
    """Runs tools and reads resources on the one backend of the process."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self._backend: Backend | None = None

    def backend(self) -> Backend:
        """Made by the first call, inside the running loop. No request yet."""
        if self._backend is None:
            config = from_env(self._env)
            if config.access == "direct":
                self._backend = _Direct(config, _policy(config))
            else:
                self._backend = _Module(config)
        return self._backend

    async def aclose(self) -> None:
        if self._backend is not None:
            await self._backend.aclose()

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> types.CallToolResult:
        tool = BY_NAME.get(name)
        if tool is None:
            return _failed(f"Unknown tool: {name}", unchanged=True)
        trace = _Trace()
        _trace.set(trace)
        try:
            given = checked_arguments(tool, arguments)
            return _answered(await tool.run(self.backend(), **given))
        except OdooError as exc:
            message = str(exc)
        except Exception as exc:
            # Its text can hold anything, customer data included.
            logger.error("%s failed unexpectedly: %s", tool.name, type(exc).__name__)
            message = str(WriteOutcomeUnknown()) if trace.changed else _UNEXPECTED
        return _failed(f"Error executing tool {tool.name}: {message}", unchanged=not trace.changed)

    async def read_resource(self, uri: str) -> resources.Content:
        try:
            found = await resources.read_resource(self.backend(), uri)
            return replace(found, text=_whole(found.text), mimetype=_whole(found.mimetype))
        except (resources.UnknownResource, OdooRecordMissing) as exc:
            code, message = INVALID_PARAMS, str(exc)
        except OdooError as exc:
            code, message = INTERNAL_ERROR, str(exc)
        except Exception as exc:
            logger.error("reading a resource failed unexpectedly: %s", type(exc).__name__)
            code, message = INTERNAL_ERROR, _UNEXPECTED
        raise MCPError(code, _whole(message), {"uri": _whole(uri)})


def _whole(value: Any) -> Any:
    """`value` with a "?" for every half of a character. The SDK cannot encode
    one, and the whole process would end with all calls that are running."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, Mapping):
        return {_whole(key): _whole(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_whole(item) for item in value]
    return value


def _not_like_a_rate_limit(text: str) -> str:
    """For updates that stopped half way: the agent has to see which were
    done. An invisible hyphen in each word keeps the words readable, also a name's such as
    "Throttle valve"; the structured result has them unchanged."""
    return _LIKE_A_RATE_LIMIT.sub(
        lambda found: re.sub(r"\b(\w)(?=\w)", rf"\1{_SOFT_HYPHEN}", found[0]), text
    )


def _failed(message: str, *, unchanged: bool) -> types.CallToolResult:
    content = types.TextContent(type="text", text=_whole(message))
    meta: dict[str, Any] | None = {NOTHING_CHANGED: True} if unchanged else None
    return types.CallToolResult(content=[content], is_error=True, _meta=meta)


def _answered(answer: dict[str, Any] | FileAnswer) -> types.CallToolResult:
    if isinstance(answer, FileAnswer):
        about = _whole(answer.result) if holds_half_characters(answer.result) else answer.result
        return _file(FileAnswer(about, answer.image))
    result: dict[str, Any] = _whole(answer) if holds_half_characters(answer) else answer
    text = json.dumps(result, ensure_ascii=False)
    # Updates that stopped half way: the agent must notice, and see which.
    stopped = result.get("success") is False
    if stopped:
        text = _not_like_a_rate_limit(text)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=result,
        is_error=stopped,
    )


def _file(answer: FileAnswer) -> types.CallToolResult:
    """The text of a file as such, not packed into JSON; an image beside it."""
    about = {k: v for k, v in answer.result.items() if v is not None and k != "text"}
    text = json.dumps(about, ensure_ascii=False, indent=2)
    if answer.result["text"] is not None:
        text += f"\n\n{answer.result['text']}"
    content: list[types.ContentBlock] = [types.TextContent(type="text", text=text)]
    if answer.image is not None:
        data = base64.b64encode(answer.image).decode("ascii")
        mimetype = answer.result["mimetype"]
        content.append(types.ImageContent(type="image", data=data, mime_type=mimetype))
    return types.CallToolResult(content=content, structured_content=answer.result)


_LISTED = [
    types.Tool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.arguments,
        output_schema=tool.result,
        annotations=types.ToolAnnotations(
            read_only_hint=tool.read_only,
            destructive_hint=tool.destructive,
            idempotent_hint=tool.idempotent,
            open_world_hint=tool.open_world,
        ),
    )
    for tool in TOOLS
]
_TEMPLATES = [
    types.ResourceTemplate(
        name=template.name,
        uri_template=template.uri,
        description=template.description,
        mime_type=template.mimetype,
    )
    for template in resources.TEMPLATES
]


def create_server(bridge: Bridge) -> Server[Any]:
    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_LISTED)

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await bridge.call_tool(params.name, params.arguments or {})

    async def list_resources(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[])  # only templates

    async def list_templates(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(resource_templates=_TEMPLATES)

    async def read_resource(
        ctx: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        found = await bridge.read_resource(params.uri)
        content: types.TextResourceContents | types.BlobResourceContents
        if found.blob is not None:
            content = types.BlobResourceContents(
                uri=params.uri, mime_type=found.mimetype, blob=found.blob
            )
        else:
            content = types.TextResourceContents(
                uri=params.uri, mime_type=found.mimetype, text=found.text or ""
            )
        return types.ReadResourceResult(contents=[content])

    return Server(
        "odoo",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_list_resource_templates=list_templates,
        on_read_resource=read_resource,
    )
