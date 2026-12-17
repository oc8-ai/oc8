"""Stdio MCP server entrypoint: `python -m mcp_bridge`.

The package is `mcp_bridge`, deliberately NOT `mcp`: this capa's root is on
PYTHONPATH (tool_pack.toml), so a local `mcp/` would shadow the installed MCP
SDK imported below. Results are JSON, redacted again on the way out.
"""

from __future__ import annotations

import asyncio
import json

import mcp.server.stdio
import mcp.types as types
from mcp.server import Server, ServerRequestContext

from . import client
from .tools.admin import CALL_HANDLERS as ADMIN_HANDLERS
from .tools.admin import TOOLS as ADMIN_TOOLS
from .tools.content import CALL_HANDLERS as CONTENT_HANDLERS
from .tools.content import TOOLS as CONTENT_TOOLS
from .tools.generic import CALL_HANDLERS as GENERIC_HANDLERS
from .tools.generic import TOOLS as GENERIC_TOOLS
from .tools.media import CALL_HANDLERS as MEDIA_HANDLERS
from .tools.media import TOOLS as MEDIA_TOOLS
from .tools.site import CALL_HANDLERS as SITE_HANDLERS
from .tools.site import TOOLS as SITE_TOOLS

ALL_TOOLS: list[types.Tool] = [
    *SITE_TOOLS,
    *CONTENT_TOOLS,
    *MEDIA_TOOLS,
    *ADMIN_TOOLS,
    *GENERIC_TOOLS,
]
ALL_HANDLERS = {
    **SITE_HANDLERS,
    **CONTENT_HANDLERS,
    **MEDIA_HANDLERS,
    **ADMIN_HANDLERS,
    **GENERIC_HANDLERS,
}


async def _on_list_tools(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(tools=ALL_TOOLS)


async def _on_call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    handler = ALL_HANDLERS.get(params.name)
    if handler is None:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"unknown tool: {params.name}")],
            is_error=True,
        )
    # An escaping exception reaches the agent as a bare "Internal server
    # error"; an is_error result carries the real reason (a WordPressError is
    # already worded for the agent and free of secrets).
    try:
        result = await handler(params.arguments or {})
    except Exception as exc:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"ERROR: {exc}")], is_error=True
        )
    text = json.dumps(client.redact(result), ensure_ascii=False, default=str)
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


server = Server("wordpress", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)


async def _run() -> None:
    async with mcp.server.stdio.stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
