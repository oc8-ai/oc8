"""HttpToolSession must be a real drop-in for McpSession over a plain REST
API with no MCP support at all -- proven against a real local HTTP server,
not a mock, so URL templating, query/body placement, and error mapping are
all exercised for real."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from oc8.agent.mcp_client import HttpToolSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("allow_loopback_outbound")]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:  # quiet test output
        return

    def do_GET(self) -> None:
        if self.path.startswith("/users/"):
            user_id = self.path.split("/users/")[1]
            if self.headers.get("Authorization") != "Bearer secret-token":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"unauthorized")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(f'{{"id": "{user_id}", "name": "Ada"}}'.encode())
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        if self.path == "/users":
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/boom":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")
            return
        if self.path == "/busy":
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.end_headers()
            self.wfile.write(b"slow down")
            return
        self.send_response(404)
        self.end_headers()


@pytest.fixture
def http_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


_TOOLS = [
    {
        "name": "get_user",
        "description": "Fetch a user by id.",
        "method": "GET",
        "url_template": "/users/{id}",
        "param_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
    },
    {
        "name": "create_user",
        "description": "Create a user.",
        "method": "POST",
        "url_template": "/users",
        "param_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    },
    {
        "name": "boom",
        "description": "Always fails.",
        "method": "POST",
        "url_template": "/boom",
        "param_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "busy",
        "description": "Always rate limited.",
        "method": "POST",
        "url_template": "/busy",
        "param_schema": {"type": "object", "properties": {}},
    },
]


async def test_discovers_tools_without_any_handshake(http_server: str) -> None:
    async with HttpToolSession(http_server, _TOOLS) as session:
        assert {t.name for t in session.tools} == {"get_user", "create_user", "boom", "busy"}


async def test_url_template_and_auth_header(http_server: str) -> None:
    async with HttpToolSession(
        http_server, _TOOLS, headers={"Authorization": "Bearer secret-token"}
    ) as session:
        result = await session.call("get_user", {"id": "42"})
        assert '"id": "42"' in result


async def test_missing_auth_header_surfaces_as_error(http_server: str) -> None:
    async with HttpToolSession(http_server, _TOOLS) as session:
        with pytest.raises(RuntimeError, match="401"):
            await session.call("get_user", {"id": "42"})


async def test_post_body_and_5xx_mapping(http_server: str) -> None:
    async with HttpToolSession(http_server, _TOOLS) as session:
        created = await session.call("create_user", {"name": "Ada"})
        assert "Ada" in created
        with pytest.raises(RuntimeError, match="500"):
            await session.call("boom", {})


async def test_missing_required_url_parameter_raises_error(http_server: str) -> None:
    async with HttpToolSession(http_server, _TOOLS) as session:
        with pytest.raises(RuntimeError, match="missing required parameter"):
            await session.call("get_user", {})


async def test_url_template_argument_cannot_escape_its_path_segment(http_server: str) -> None:
    """A model-supplied argument must not be able to traverse out from under
    the path segment its placeholder fills. Unescaped, "/users/{id}" with
    id="42/../secret" builds "/users/42/../secret" -- a path httpx normalizes
    to "/secret" before the request even leaves this process, a real
    traversal against a real API. Percent-encoding the "/" keeps the whole
    value inside the one path segment, so the server sees it literally."""
    async with HttpToolSession(
        http_server, _TOOLS, headers={"Authorization": "Bearer secret-token"}
    ) as session:
        result = await session.call("get_user", {"id": "42/../secret"})
        assert '"id": "42%2F..%2Fsecret"' in result


async def test_a_rate_limited_answer_carries_its_retry_after(http_server: str) -> None:
    from oc8.agent.http_tools import HttpToolError

    async with HttpToolSession(http_server, _TOOLS) as session:
        with pytest.raises(HttpToolError) as caught:
            await session.call("busy", {})
    assert caught.value.status == 429
    assert caught.value.retry_after == "7"
