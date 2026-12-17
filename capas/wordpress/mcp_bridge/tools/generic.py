"""Generic tools: any route of the site's REST API, under the same guards.

These reach what the dedicated tools do not cover (WooCommerce, SEO and form
plugins, custom post endpoints). They are the widest door in the capa, so
each one checks its own arguments before the client checks them again:

- the path goes through `client.safe_path`, so it stays on the site's API
  root and off the blocked routes, and a refusal names the tool;
- the verb is fixed by the tool (`api_write` takes POST, PUT or PATCH only);
- params are a flat object of scalars or lists of scalars, and neither params
  nor the body may carry WordPress's route or verb fields;
- the body is a JSON object or array, never a string, so no raw form body can
  be smuggled in; no headers or raw content are ever passed;
- writes and deletes stay off the routes a dedicated tool owns (users,
  plugins, themes, settings), so the rules those tools add (no caller
  password, plugins install inactive) cannot be undone here, and no write
  sets a password-like field at any depth.

Answers are slimmed and redacted like every other tool's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import unquote

from mcp.types import Tool

from .. import client, shaping
from ._common import _schema

_WRITE_METHODS = ("POST", "PUT", "PATCH")
_SCALARS = (str, int, float, bool)
#: Routes the generic writes leave to the dedicated tools, which carry extra
#: rules; matched on the decoded, lowercased path at a segment boundary.
_DEDICATED = (
    (
        "/wp/v2/users",
        "wordpress_create_user, wordpress_update_user or wordpress_delete_user",
    ),
    (
        "/wp/v2/plugins",
        "wordpress_install_plugin, wordpress_activate_plugin, wordpress_deactivate_plugin "
        "or wordpress_delete_plugin",
    ),
    ("/wp/v2/themes", "wordpress_activate_theme"),
    ("/wp/v2/settings", "wordpress_update_settings"),
)


def _refuse(tool: str, error: client.WordPressError) -> client.WordPressError:
    return client.WordPressError(f"{tool}: {error}", code=error.code, status=error.status)


def _path(tool: str, args: Mapping[str, Any]) -> str:
    path = args.get("path")
    if not isinstance(path, str):
        raise client.WordPressError(
            f"{tool}: path must be a string starting with '/', e.g. '/wc/v3/orders'.",
            code="bad_path",
        )
    try:
        return client.safe_path(path)
    except client.WordPressError as exc:
        raise _refuse(tool, exc) from None


def _route(path: str) -> str:
    """The path as WordPress will match it: decoded (safe_path has already
    bounded the layers and refused encoded slashes), lowercased, without a
    trailing '/'."""
    route = path
    while (decoded := unquote(route)) != route:
        route = decoded
    route = route.lower()
    return route[:-1] if len(route) > 1 and route.endswith("/") else route


def _gate(tool: str, path: str) -> None:
    route = _route(path)
    for prefix, dedicated in _DEDICATED:
        if route == prefix or route.startswith(prefix + "/"):
            raise client.WordPressError(
                f"{tool}: {prefix} is changed only through its dedicated tools "
                f"({dedicated}), which keep their own safety rules. "
                "wordpress_api_get may still read it.",
                code="use_dedicated_tool",
            )


#: Short names WordPress and plugins also use for a password field (`user_pass`
#: in core, `pass`/`pwd` in login forms), matched exactly: as substrings they
#: would refuse ordinary fields such as `passive` or `bypass`.
_PASSWORD_NAMES = frozenset({"pass", "pwd", "user_pass"})


def _is_password_key(key: Any) -> bool:
    lowered = str(key).lower()
    return "password" in lowered or lowered in _PASSWORD_NAMES


def _password_key(value: Any) -> str | None:
    """The first password-like key at any depth, or None."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_password_key(key):
                return str(key)
            found = _password_key(item)
            if found is not None:
                return found
    elif isinstance(value, list | tuple):
        for item in value:
            found = _password_key(item)
            if found is not None:
                return found
    return None


def _no_passwords(tool: str, value: Any, where: str) -> None:
    key = _password_key(value)
    if key is not None:
        raise client.WordPressError(
            f"{tool}: the {where} field {key!r} is not allowed: the generic tools never "
            "set a password. Users reset their own through 'Lost your password?'.",
            code="password_field",
        )


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, _SCALARS)


def _params(tool: str, args: Mapping[str, Any]) -> dict[str, Any] | None:
    params = args.get("params")
    if params is None:
        return None
    if not isinstance(params, Mapping):
        raise client.WordPressError(
            f"{tool}: params must be an object of query names and values.", code="bad_params"
        )
    for key, value in params.items():
        flat = _is_scalar(value) or (
            isinstance(value, list) and all(_is_scalar(item) for item in value)
        )
        if not flat:
            raise client.WordPressError(
                f"{tool}: the query value of {key!r} must be a string, number, boolean or a "
                "list of those.",
                code="bad_params",
            )
    try:
        client.check_fields(params, "query")
    except client.WordPressError as exc:
        raise _refuse(tool, exc) from None
    return dict(params)


def _body(tool: str, args: Mapping[str, Any]) -> Any:
    body = args.get("body")
    if body is None:
        return None
    if isinstance(body, Mapping):
        try:
            client.check_fields(body, "body")
        except client.WordPressError as exc:
            raise _refuse(tool, exc) from None
        return dict(body)
    if isinstance(body, list):
        return list(body)
    raise client.WordPressError(
        f"{tool}: body must be a JSON object or array, not {type(body).__name__}.",
        code="bad_body",
    )


def _result(page: client.Page) -> dict[str, Any]:
    return {
        "status": page.status,
        "data": shaping.slim(client.redact(page.data)),
        "total": page.total,
        "total_pages": page.total_pages,
    }


async def wordpress_api_get(args: Mapping[str, Any]) -> dict[str, Any]:
    tool = "wordpress_api_get"
    path = _path(tool, args)
    params = _params(tool, args)
    return _result(await client.request("GET", path, params=params))


async def wordpress_api_write(args: Mapping[str, Any]) -> dict[str, Any]:
    tool = "wordpress_api_write"
    method = args.get("method")
    verb = method.upper() if isinstance(method, str) else None
    if verb not in _WRITE_METHODS:
        raise client.WordPressError(
            f"{tool}: method must be one of POST, PUT or PATCH, not {method!r}. Use "
            "wordpress_api_get to read and wordpress_api_delete to delete.",
            code="bad_method",
        )
    path = _path(tool, args)
    _gate(tool, path)
    params = _params(tool, args)
    _no_passwords(tool, params, "query")
    body = _body(tool, args)
    _no_passwords(tool, body, "body")
    return _result(await client.request(verb, path, params=params, json=body))


async def wordpress_api_delete(args: Mapping[str, Any]) -> dict[str, Any]:
    tool = "wordpress_api_delete"
    path = _path(tool, args)
    _gate(tool, path)
    params = _params(tool, args)
    _no_passwords(tool, params, "query")
    return _result(await client.request("DELETE", path, params=params))


# --- tool definitions -----------------------------------------------------------

_PATH = {
    "type": "string",
    "description": (
        "Route under the site's REST API root, starting with '/', e.g. '/wc/v3/orders' or "
        "'/wp/v2/posts/12'. No host, no '..', no query string (use params)."
    ),
}
_PARAMS = {
    "type": "object",
    "description": (
        "Query parameters: a flat object whose values are strings, numbers, booleans or "
        'lists of those, e.g. {"per_page": 20, "status": "processing"}.'
    ),
    "additionalProperties": {
        "anyOf": [
            {"type": ["string", "number", "boolean", "null"]},
            {"type": "array", "items": {"type": ["string", "number", "boolean", "null"]}},
        ]
    },
}
_OFF_LIMITS = (
    "Users, plugins, themes and settings are changed only through their dedicated "
    "wordpress_* tools, and /batch is refused. "
)
_RESULT = (
    "Returns {status, data, total, total_pages}; total and total_pages come from the "
    "X-WP-Total headers when the route pages its results. Secret-looking fields are "
    "redacted. Run wordpress_site_info first to see which namespaces (plugins) the "
    "site exposes; prefer a dedicated wordpress_* tool when one exists."
)

TOOLS: list[Tool] = [
    Tool(
        name="wordpress_api_get",
        description=(
            "Read any route of the site's REST API with GET, e.g. WooCommerce orders "
            "('/wc/v3/orders') or a plugin's own endpoints. " + _RESULT
        ),
        input_schema=_schema({"path": _PATH, "params": _PARAMS}, ["path"]),
    ),
    Tool(
        name="wordpress_api_write",
        description=(
            "Create or change something through any route of the site's REST API with "
            "POST, PUT or PATCH and a JSON body. Changes are live on the site. No password fields. "
            + _OFF_LIMITS
            + _RESULT
        ),
        input_schema=_schema(
            {
                "path": _PATH,
                "method": {"type": "string", "enum": list(_WRITE_METHODS)},
                "body": {
                    "type": ["object", "array"],
                    "description": "JSON body: an object or an array.",
                },
                "params": _PARAMS,
            },
            ["path", "method"],
        ),
    ),
    Tool(
        name="wordpress_api_delete",
        description=(
            "Delete something through any route of the site's REST API with DELETE. Many "
            "routes move to the trash unless params has force=true, which is permanent. "
            + _OFF_LIMITS
            + _RESULT
        ),
        input_schema=_schema({"path": _PATH, "params": _PARAMS}, ["path"]),
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "wordpress_api_get": wordpress_api_get,
    "wordpress_api_write": wordpress_api_write,
    "wordpress_api_delete": wordpress_api_delete,
}
