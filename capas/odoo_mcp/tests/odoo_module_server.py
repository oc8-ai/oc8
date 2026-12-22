"""A small HTTP/1.1 server that speaks the protocol of Odoo's "MCP Server"
module, for tests over real sockets. It can misbehave on the wire: drop a
connection before or after it did the work, stay silent, or send rubbish.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import xmlrpc.client
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

DB = "acme-prod-db"
LOGIN = "bridge-bot@acme.test"
KEY = "0123456789abcdef0123456789abcdef01234567"
PASSWORD = "p\u00e4ss wort"
UID = 7


@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    connection: int

    @property
    def rpc(self) -> tuple[Any, ...]:
        return xmlrpc.client.loads(self.body, use_builtin_types=True)[0]


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


class Drop(Exception):
    """Close the connection without an answer."""


class CorruptTls(Exception):
    """Answer with a TLS record that does not decrypt."""


def ok(data: Any) -> Reply:
    return Reply(body=json.dumps({"success": True, "data": data, "meta": {}}).encode())


def refused(status: int, message: str) -> Reply:
    error = {"message": message, "code": f"E{status}"}
    return Reply(status, json.dumps({"success": False, "error": error}).encode())


def rpc(value: Any) -> Reply:
    return Reply(body=xmlrpc.client.dumps((value,), methodresponse=True, allow_none=True).encode())


def fault(code: int, text: str) -> Reply:
    return Reply(body=xmlrpc.client.dumps(xmlrpc.client.Fault(code, text)).encode())


Handler = Callable[[Request], Any]


def matches(domain: list[Any], value_of: Callable[[str], Any]) -> bool:
    """Whether a record fits an Odoo domain. `value_of` gives the value a
    field, or a path of fields, has in it."""

    def holds(condition: Any) -> bool:
        path, operator, expected = condition
        if path == 1:
            return True
        value = value_of(path)
        if operator == "ilike":
            return str(expected).lower() in str(value or "").lower()
        checks = {"=": lambda: value == expected, "!=": lambda: value != expected}
        return checks.get(operator, lambda: value in expected)()

    results: list[bool] = []
    for item in reversed(domain):
        if item == "!":
            results.append(not results.pop())
        elif item in ("&", "|"):
            first, second = results.pop(), results.pop()
            results.append((first and second) if item == "&" else (first or second))
        else:
            results.append(holds(item))
    return all(results)


class FakeOdoo:
    """Answers like the module does; a test replaces `execute` or `routes`."""

    def __init__(self) -> None:
        self.requests: list[Request] = []
        self.connections = 0
        self.running = 0
        self.peak = 0
        self.password = PASSWORD
        self.key = KEY
        self.sessions: set[str] = set()
        self.routes: dict[str, Handler] = {
            "/mcp/auth/validate": self._validate,
            "/mcp/models": self._rest(lambda r: ok({"models": [{"model": "a.b", "name": "AB"}]})),
            "/mcp/xmlrpc/common": self._authenticate,
            "/web/session/authenticate": self._session,
            "/mcp/xmlrpc/object": lambda r: self.execute(r),
        }
        self.execute: Handler = lambda r: rpc(True)
        self.access: Handler = lambda r: ok(
            {
                "model": r.path.split("/")[3],
                "enabled": True,
                "operations": {"read": True, "create": True, "write": True, "unlink": False},
            }
        )
        self.tls: ssl.SSLContext | None = None
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    def count(self, path: str) -> int:
        return sum(r.path == path for r in self.requests)

    @property
    def executed(self) -> int:
        return self.count("/mcp/xmlrpc/object")

    @property
    def url(self) -> str:
        assert self._server is not None
        scheme = "https" if self.tls else "http"
        return f"{scheme}://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def _known(self, request: Request) -> bool:
        cookie = request.headers.get("cookie", "")
        session = dict(c.split("=", 1) for c in cookie.split("; ") if c).get("session_id")
        return request.headers.get("x-api-key") == self.key or session in self.sessions

    def _rest(self, handler: Handler) -> Handler:
        def guarded(request: Request) -> Any:
            if not self._known(request):
                return refused(401, "Authentication required.")
            return handler(request)

        return guarded

    def _validate(self, request: Request) -> Reply:
        if not self._known(request):
            return refused(401, "Authentication required.")
        return ok({"valid": True, "user_id": UID, "auth_method": "api_key"})

    def _authenticate(self, request: Request) -> Reply:
        db, login, secret, _ = request.rpc
        return rpc(UID if (db, login, secret) == (DB, LOGIN, self.password) else False)

    def _session(self, request: Request) -> Reply:
        params = json.loads(request.body)["params"]
        if params != {"db": DB, "login": LOGIN, "password": self.password}:
            return Reply(body=json.dumps({"error": {"message": "Access Denied"}}).encode())
        session = f"session-{len(self.sessions) + 1}"
        self.sessions = {session}
        return Reply(
            body=json.dumps({"result": {"uid": UID}}).encode(),
            headers={"Set-Cookie": f"session_id={session}; Path=/; HttpOnly"},
        )

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self.tls)

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        self.drop_all()

    def drop_all(self) -> None:
        for writer in self._writers:
            writer.transport.abort()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        number = self.connections
        self._writers.add(writer)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                first, *lines = head.decode("latin-1").rstrip().split("\r\n")
                method, path, _ = first.split(" ")
                headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines)}
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                request = Request(method, path, headers, body, number)
                self.requests.append(request)
                self.running += 1
                self.peak = max(self.peak, self.running)
                try:
                    reply = await self._answer(request)
                finally:
                    self.running -= 1
                extra = "".join(f"{k}: {v}\r\n" for k, v in reply.headers.items())
                writer.write(
                    f"HTTP/1.1 {reply.status} X\r\nContent-Length: {len(reply.body)}\r\n"
                    f"{extra}\r\n".encode()
                    + reply.body
                )
                await writer.drain()
        except CorruptTls:
            os.write(writer.get_extra_info("socket").fileno(), b"\x17\x03\x03\x00\x20" + bytes(32))
            await asyncio.sleep(0.1)
        except (Drop, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.transport.abort()

    async def _answer(self, request: Request) -> Reply:
        handler = self.routes.get(request.path)
        if handler is None and request.path.endswith("/access"):
            handler = self._rest(lambda r: self.access(r))
        if handler is None:
            return Reply(404, b"<html>Not found</html>")
        reply = handler(request)
        if isinstance(reply, Awaitable):
            reply = await reply
        assert isinstance(reply, Reply)
        return reply
