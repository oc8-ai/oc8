from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Drop every cached `connector`/`mcp_bridge` module: both names are shared
    by every capa, and sys.modules is keyed by name, not path."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge"} or n.startswith(("connector.", "mcp_bridge."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import json  # noqa: E402
from collections.abc import Callable  # noqa: E402

import mcp.types as types  # noqa: E402
from mcp_bridge import __main__ as bridge  # noqa: E402
from mcp_bridge import client  # noqa: E402
from mcp_bridge.tools import content  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

_NO_CTX: Any = None


def _text(result: types.CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, types.TextContent), block
    return block.text


def test_server_constructs() -> None:
    assert bridge.server.create_initialization_options().server_name == "wordpress"


def test_every_tool_is_listed_once_with_a_schema() -> None:
    names = [t.name for t in bridge.ALL_TOOLS]
    assert len(names) == len(set(names))
    for tool in bridge.ALL_TOOLS:
        assert tool.name.startswith("wordpress_"), tool.name
        assert tool.input_schema["type"] == "object", tool.name
        assert tool.description, tool.name
    assert set(bridge.ALL_HANDLERS) == set(names)


@pytest.mark.asyncio
async def test_list_tools_returns_every_aggregated_tool() -> None:
    result = await bridge._on_list_tools(_NO_CTX, None)
    assert [t.name for t in result.tools] == [t.name for t in bridge.ALL_TOOLS]


@pytest.mark.asyncio
async def test_call_tool_returns_redacted_json(
    fake_wordpress: Callable[[Any], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content, "_content_bases", None)
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/types", {"post": {"rest_base": "posts"}})
    fake.on("GET", "/wp/v2/posts/5", {"id": 5, "status": "draft", "title": "t"})
    params = types.CallToolRequestParams(name="wordpress_get_post", arguments={"id": 5})
    result = await bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is False
    assert json.loads(_text(result))["id"] == 5


@pytest.mark.asyncio
async def test_a_wordpress_error_reaches_the_model_as_a_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(method: str, path: str, **kwargs: Any) -> Any:
        raise client.WordPressError("rest_forbidden (HTTP 403)", code="rest_forbidden", status=403)

    monkeypatch.setattr(client, "request", refuse)
    params = types.CallToolRequestParams(name="wordpress_site_info", arguments={})
    result = await bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is True
    assert "rest_forbidden" in _text(result)


@pytest.mark.asyncio
async def test_unknown_tool_is_an_error() -> None:
    params = types.CallToolRequestParams(name="nope", arguments={})
    result = await bridge._on_call_tool(_NO_CTX, params)
    assert result.is_error is True
    assert "unknown tool" in _text(result)
