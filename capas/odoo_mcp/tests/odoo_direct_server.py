"""An Odoo without an add-on, for tests over real sockets: JSON-2 from version
19 on, `/jsonrpc`, and the web client's version route.

It knows Odoo's own argument names and refuses others, so a wrong mapping in
the bridge fails here as it would there. Every error carries a `debug` text
that nobody may ever see again.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from odoo_module_server import DB, KEY, LOGIN, PASSWORD, UID, FakeOdoo, Reply, Request

DEBUG = "Traceback (most recent call last):\n  File debug-only.py\nValueError: debug-only"

#: Odoo's names for what its methods take first; the rest is keyword only.
SIGNATURES = {
    "fields_get": (),
    "search": ("domain",),
    "search_count": ("domain",),
    "formatted_read_group": ("domain",),
    "read_group": ("domain",),
    "read": ("ids", "fields"),
    "create": ("vals_list",),
    "write": ("ids", "vals"),
    "unlink": ("ids",),
    "message_post": ("ids",),
}


@dataclass
class Call:
    model: str
    method: str
    args: list[Any]
    kwargs: dict[str, Any]


class Raised(Exception):
    """An exception inside Odoo, by its full name."""

    def __init__(self, name: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.name = name
        self.message = message
        by_name = {"AccessDenied": 403, "AccessError": 403, "NotFound": 404, "UserError": 422}
        self.status = status or by_name.get(name.rpartition(".")[2], 500)

    def body(self) -> dict[str, Any]:
        return {"name": self.name, "message": self.message, "arguments": [], "debug": DEBUG}


def _json(status: int, body: Any) -> Reply:
    return Reply(status, json.dumps(body).encode(), {"Content-Type": "application/json"})


class DirectOdoo(FakeOdoo):
    """`run` does the work: it gets a `Call` and returns a value, a whole
    `Reply`, or raises `Raised` or `Drop`."""

    def __init__(self, version: int | str = 19) -> None:
        super().__init__()
        self.version = version
        self.key_uid = UID
        #: What JSON-2 answers when asked for nothing but a user's login name.
        self.own_login: Callable[[], Any] = lambda: [
            {"id": self.key_uid, "login": LOGIN if self.key_uid == UID else "someone@else.test"}
        ]
        self.calls: list[Call] = []
        self.run: Callable[[Call], Any] = lambda call: True
        self.routes = {
            "/jsonrpc": self._jsonrpc,
            "/web/webclient/version_info": lambda r: _json(200, {"result": self._version()}),
        }

    def services(self) -> list[str]:
        """What was asked for on /jsonrpc and JSON-2, in order."""
        found = []
        for request in self.requests:
            if request.path == "/jsonrpc":
                params = json.loads(request.body)["params"]
                found.append(params["method"])
            else:
                found.append(request.path)
        return found

    def _version(self) -> dict[str, Any]:
        return {"server_version_info": [self.version, 0, 0, "final", 0, ""], "protocol_version": 1}

    async def _answer(self, request: Request) -> Reply:
        if request.path.startswith("/json/2/") and self.version == 19:
            return await self._json2(request)
        return await super()._answer(request)

    async def _run(self, call: Call) -> Any:
        self.calls.append(call)
        result = self.run(call)
        return await result if isinstance(result, Awaitable) else result

    async def _json2(self, request: Request) -> Reply:
        *_, model, method = request.path.split("/")
        if request.headers["x-odoo-database"] != DB:
            return Reply(404, b"<html>Not found</html>")
        assert request.headers["content-type"] == "application/json"
        if request.headers["authorization"] != f"bearer {self.key}":
            return _json(401, Raised("werkzeug.exceptions.Unauthorized", "Invalid apikey").body())
        given = json.loads(request.body)
        if (model, method) == ("res.users", "context_get"):
            return _json(200, {"lang": "en_US", "tz": False, "uid": self.key_uid})
        if (model, method, given.get("fields")) == ("res.users", "read", ["login"]):
            assert given == {"ids": [self.key_uid], "fields": ["login"]}
            found = self.own_login()
            return found if isinstance(found, Reply) else _json(200, found)
        names = SIGNATURES[method]
        args = [given.pop(name) for name in names if name in given]
        # Always a list of values here, and always a list of ids back.
        alone = method == "create" and len(args[0]) == 1
        if alone:
            args = [args[0][0]]
        try:
            result = await self._run(Call(model, method, args, given))
        except Raised as exc:
            return _json(exc.status, exc.body())
        if isinstance(result, Reply):
            return result
        if method in ("create", "message_post") and not isinstance(result, list):
            result = [result]
        return _json(200, result)

    async def _jsonrpc(self, request: Request) -> Reply:
        body = json.loads(request.body)
        assert (body["jsonrpc"], body["method"]) == ("2.0", "call")
        params = body["params"]
        try:
            result = getattr(self, f"_{params['service']}_{params['method']}")(*params["args"])
            if inspect.isawaitable(result):
                result = await result
        except Raised as exc:
            error = {"code": 200, "message": "Odoo Server Error", "data": exc.body()}
            return _json(200, {"jsonrpc": "2.0", "id": None, "error": error})
        if isinstance(result, Reply):
            return result
        # Odoo leaves the result out when there is none.
        found = {} if result is None else {"result": result}
        return _json(200, {"jsonrpc": "2.0", "id": None, **found})

    def _common_version(self) -> dict[str, Any]:
        return self._version()

    def _uid_of(self, db: str, secret: str) -> int | None:
        if db != DB:
            raise Raised("psycopg2.OperationalError", f'at db-host-7: "{db}" does not exist')
        return {self.key: self.key_uid, self.password: UID}.get(secret)

    def _common_authenticate(self, db: str, login: str, secret: str, env: Any) -> int | bool:
        uid = self._uid_of(db, secret)
        return UID if login == LOGIN and uid == UID else False

    async def _object_execute_kw(
        self, db: str, uid: int, secret: str, model: str, method: str, args: Any, kwargs: Any
    ) -> Any:
        if self._uid_of(db, secret) != uid:
            raise Raised("odoo.exceptions.AccessDenied", "Access Denied")
        assert len(args) <= len(SIGNATURES[method])
        return await self._run(Call(model, method, args, kwargs))


__all__ = ["DB", "DEBUG", "KEY", "LOGIN", "PASSWORD", "UID", "Call", "DirectOdoo", "Raised"]
