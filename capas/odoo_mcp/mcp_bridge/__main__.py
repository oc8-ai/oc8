"""Stdio MCP server entrypoint: `python -m mcp_bridge`.

The package is `mcp_bridge`, deliberately NOT `mcp`: this capa's root is on
PYTHONPATH (tool_pack.toml), so a local `mcp/` would shadow the installed MCP
SDK. Uses the constructor-callback API of mcp 2.x, like capas/moodle.

stdout carries MCP and nothing else. The log goes to stderr; its level is
OC8_MCP_LOG_LEVEL (a name oc8 passes on to every tool server), WARNING unless
set. Of a line another library logs, only its place and the type of the error
are written: such texts quote requests, addresses and customers' data.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from typing import Any

import mcp.server.stdio

from mcp_bridge.server import Bridge, create_server

LOG_LEVEL_ENV = "OC8_MCP_LOG_LEVEL"
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

logger = logging.getLogger("mcp_bridge")


class _Discreet(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        own = record.name.partition(".")[0] == logger.name
        text = record.getMessage() if own else f"line {record.lineno}"
        if record.exc_info and record.exc_info[0]:
            text += f" ({record.exc_info[0].__name__})"
        return f"{record.levelname} {record.name}: {text}"


def _set_up_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_Discreet())
    level = level.strip().upper()
    logging.basicConfig(
        level=level if level in _LEVELS else "WARNING", handlers=[handler], force=True
    )
    # Python prints these with their text and traceback otherwise.
    logging.raiseExceptions = False
    logging.captureWarnings(True)

    def left_over(unraised: Any) -> None:
        logger.error("an error was left over: %s", unraised.exc_type.__name__)

    sys.unraisablehook = left_over
    threading.excepthook = left_over


async def _run(bridge: Bridge) -> None:
    server = create_server(bridge)
    try:
        async with mcp.server.stdio.stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await bridge.aclose()


def main() -> None:
    _set_up_logging(os.environ.get(LOG_LEVEL_ENV, ""))
    try:
        asyncio.run(_run(Bridge(os.environ)))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("the bridge stopped: %s", type(exc).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
