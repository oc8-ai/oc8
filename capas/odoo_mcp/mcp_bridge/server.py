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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import mcp.types as types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError

from mcp_bridge import resources
from mcp_bridge.attachments import FileAnswer
from mcp_bridge.config import from_env
from mcp_bridge.errors import OdooError, OdooRecordMissing, WriteOutcomeUnknown
from mcp_bridge.module_backend import Backend, ModuleBackend
from mcp_bridge.tools import BY_NAME, TOOLS, checked_arguments

INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_UNEXPECTED = (
    "Something unexpected went wrong in the Odoo bridge. Nothing was changed in Odoo by this call."
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _Trace:
    """Whether the current call may have changed something in Odoo."""

    changed: bool = False


_trace: contextvars.ContextVar[_Trace | None] = contextvars.ContextVar(
    "oc8_odoo_bridge_trace", default=None
)


class _TracedBackend(ModuleBackend):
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
            return await super().call(model, method, args, kwargs, write=write, start_by=start_by)
        except WriteOutcomeUnknown:
            raise
        except OdooError:
            if trace is not None:
                trace.changed = before  # provably not carried out
            raise


class Bridge:
    """Runs tools and reads resources on the one backend of the process."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self._backend: Backend | None = None

    def backend(self) -> Backend:
        """Made by the first call, inside the running loop. No request yet."""
        if self._backend is None:
            self._backend = _TracedBackend(from_env(self._env))
        return self._backend

    async def aclose(self) -> None:
        if self._backend is not None:
            await self._backend.aclose()

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> types.CallToolResult:
        tool = BY_NAME.get(name)
        if tool is None:
            return _failed(f"Unknown tool: {name}")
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
        return _failed(f"Error executing tool {tool.name}: {message}")

    async def read_resource(self, uri: str) -> resources.Content:
        try:
            return await resources.read_resource(self.backend(), uri)
        except (resources.UnknownResource, OdooRecordMissing) as exc:
            code, message = INVALID_PARAMS, str(exc)
        except OdooError as exc:
            code, message = INTERNAL_ERROR, str(exc)
        except Exception as exc:
            logger.error("reading a resource failed unexpectedly: %s", type(exc).__name__)
            code, message = INTERNAL_ERROR, _UNEXPECTED
        raise MCPError(code, message, {"uri": uri})


def _failed(message: str) -> types.CallToolResult:
    content = types.TextContent(type="text", text=message)
    return types.CallToolResult(content=[content], is_error=True)


def _answered(answer: dict[str, Any] | FileAnswer) -> types.CallToolResult:
    if isinstance(answer, FileAnswer):
        return _file(answer)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(answer, ensure_ascii=False))],
        structured_content=answer,
        # Updates that stopped half way: the agent must notice, and see which.
        is_error=answer.get("success") is False,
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
