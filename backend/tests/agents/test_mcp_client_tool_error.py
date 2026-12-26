"""McpSession.call() must surface a protocol-level tool failure as an
exception, not as ordinary text.

WHY THIS EXISTS. The MCP SDK's own call_tool() never raises for a tool that
ran and then rejected the call (e.g. Odoo refusing an unknown field) -- it
comes back as an ordinary CallToolResult with `is_error=True` and the error
message in `.content`. Before this fix, mcp_client.py's call() only ever
looked at `.content`, so that result was indistinguishable from a genuine
success. Every caller (engine.py's step loop, internal_agent.py's /tool
endpoint) treats an exception from call() as the tool failing
(`except Exception as exc: output = f"ERROR: {exc}"`) -- so without this,
that convention silently never fired for a real protocol-level tool error:
PostToolUseFailure never dispatched, and the department cache had no signal
telling it the request it just cached led to a real failure. Live-observed
2026-08-26 on the odoo_mcp plugin (Odoo rejecting an invalid `sla_date`
field), reproduced here with a real stdio MCP server so the fix is proven
against the SDK's actual behaviour, not an assumption about its shape.

The fixture below raises `ToolError` rather than a bare `ValueError`. As of
MCP SDK 2.0, a bare exception from a tool body is treated as a crash: the
server withholds its text from the client on purpose (`Error executing tool
<name>`, nothing more) and only logs the real message server-side. Only
`ToolError` -- an "anticipated" failure -- keeps its message on the wire.
A well-behaved MCP server raises `ToolError` for exactly this kind of
validation rejection; this fixture models that server, not the client
change, since `mcp_client.py` has nothing to fix here -- it already raises
whatever text the server chose to send.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from oc8.agent import mcp_pool
from oc8.agent.mcp_client import NOTHING_CHANGED_META, REFUSED_META, McpSession, McpToolError

pytestmark = pytest.mark.asyncio

_REJECTS_THE_CALL = """
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

mcp = FastMCP("rejects")


@mcp.tool()
def search_records(model: str) -> str:
    "Mirrors Odoo rejecting an unknown field."
    raise ToolError("Invalid field 'sla_date' in request")


mcp.run()
"""


_SAYS_WHAT_IT_CHANGED = """
import asyncio

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[types.Tool(name="t", input_schema={"type": "object"})])


async def call_tool(ctx, params):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="rate limit: nothing was changed")],
        is_error=True,
        _meta=params.arguments.get("meta"),
    )


async def main():
    server = Server("says", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


asyncio.run(main())
"""


def _server(tmp_path: Path, source: str) -> tuple[str, list[str]]:
    script = tmp_path / "server.py"
    script.write_text(source)
    return sys.executable, [str(script)]


async def test_a_tool_level_rejection_raises_instead_of_returning_as_success(
    tmp_path: Path,
) -> None:
    command, args = _server(tmp_path, _REJECTS_THE_CALL)
    async with McpSession(command, args) as session:
        with pytest.raises(RuntimeError, match="Invalid field 'sla_date'"):
            await session.call("search_records", {"model": "helpdesk.ticket"})


async def test_only_the_structured_signal_says_that_it_was_refused(tmp_path: Path) -> None:
    command, args = _server(tmp_path, _SAYS_WHAT_IT_CHANGED)
    async with McpSession(command, args) as session:
        for meta, refused in (
            ({REFUSED_META: True}, True),
            ({REFUSED_META: 1}, False),
            (None, False),
        ):
            with pytest.raises(McpToolError) as caught:
                await session.call("t", {"meta": meta})
            assert caught.value.refused is refused, meta


async def test_only_the_structured_signal_says_that_nothing_was_changed(tmp_path: Path) -> None:
    """Through the pool, which turns this error into a throttled one."""
    command, args = _server(tmp_path, _SAYS_WHAT_IT_CHANGED)
    try:
        for meta, unchanged in (
            ({NOTHING_CHANGED_META: True}, True),
            ({NOTHING_CHANGED_META: "true"}, False),
            ({NOTHING_CHANGED_META: False}, False),
            ({"other": True}, False),
            (None, False),
        ):
            with pytest.raises(McpToolError) as caught:
                await mcp_pool.call(
                    uuid.uuid4(),
                    command=command,
                    args=args,
                    env={},
                    tool="t",
                    arguments={"meta": meta},
                    identity=mcp_pool.NOBODY,
                )
            assert isinstance(caught.value, mcp_pool.McpThrottled)
            assert mcp_pool.changed_nothing(caught.value) is unchanged, meta
    finally:
        await mcp_pool.close_all()
