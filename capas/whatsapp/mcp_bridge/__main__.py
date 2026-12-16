"""Stdio MCP server entrypoint: `python -m mcp_bridge`.

The package is `mcp_bridge`, not `mcp`: this capa's own root is on PYTHONPATH
(tool_pack.toml), so a local `mcp/` would shadow the installed MCP SDK the
imports below need. Uses mcp 2's constructor-callback API.
"""

from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import quote

import mcp.server.stdio
from mcp import types
from mcp.server import Server, ServerRequestContext

from .client import WhatsAppError
from .tools import CALL_HANDLERS, TOOLS, FileContent, close


async def _on_list_tools(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(tools=TOOLS)


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"ERROR: {text}")], is_error=True
    )


async def _on_call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    handler = CALL_HANDLERS.get(params.name)
    if handler is None:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"unknown tool: {params.name}")],
            is_error=True,
        )
    # A WhatsAppError is worded here and carries neither Meta's text nor the
    # token; anything else is named by its class only.
    try:
        result = await handler(params.arguments or {})
    except WhatsAppError as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error(f"the WhatsApp tool failed ({type(exc).__name__})")
    if isinstance(result, FileContent):
        return types.CallToolResult(content=_file_content(result))
    text = json.dumps(result, ensure_ascii=False, default=str)
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


def _file_content(file: FileContent) -> list[types.ContentBlock]:
    """The details as text, the file as an embedded blob: core keeps the blob
    as a file of the run, named by the URI's last segment."""
    return [
        types.TextContent(type="text", text=json.dumps(file.details, ensure_ascii=False)),
        types.EmbeddedResource(
            type="resource",
            resource=types.BlobResourceContents(
                uri=f"attachment:///{quote(file.name, safe='')}",
                mime_type=file.mime_type,
                blob=base64.b64encode(file.data).decode(),
            ),
        ),
    ]


server = Server("whatsapp", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)


async def _run() -> None:
    try:
        async with mcp.server.stdio.stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
