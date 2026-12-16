"""Users, menus, plugins, themes and site settings."""

from __future__ import annotations

import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.types import Tool

from .. import client, shaping
from ._common import _PAGING, _listing, _paging, _record, _record_id, _schema

_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_USER_FIELDS = (
    "name",
    "email",
    "roles",
    "first_name",
    "last_name",
    "nickname",
    "description",
    "url",
)
_USER_KEEP = (
    "id",
    "username",
    "name",
    "email",
    "roles",
    "first_name",
    "last_name",
    "registered_date",
    "slug",
    "link",
)
_MENU_ITEM_FIELDS = ("title", "url", "menu_order", "parent")
_NO_ROUTE = "rest_no_route"


def _is_no_route(exc: client.WordPressError) -> bool:
    return exc.code == _NO_ROUTE or exc.status == 404


def _without_passwords(value: Any) -> Any:
    """A copy with every `password`-ish key dropped, at any depth: the client
    would redact the value, but a user result has no use for the key at all."""
    if isinstance(value, Mapping):
        return {
            k: _without_passwords(v) for k, v in value.items() if "password" not in str(k).lower()
        }
    if isinstance(value, list | tuple):
        return [_without_passwords(item) for item in value]
    return value


def _user(item: Any) -> Any:
    item = _without_passwords(shaping.slim(item))
    if isinstance(item, Mapping):
        return {k: item[k] for k in _USER_KEEP if k in item}
    return item


def _plugin_id(args: Mapping[str, Any]) -> str:
    value = args.get("plugin")
    parts = value.split("/") if isinstance(value, str) else []
    if not 1 <= len(parts) <= 2 or any(not _NAME.match(p) or p == "." or ".." in p for p in parts):
        raise client.WordPressError(
            "plugin must be the id from wordpress_list_plugins, such as 'akismet/akismet' "
            f"(letters, digits, '.', '_' and '-', at most one '/'; got {value!r}).",
            code="bad_plugin",
        )
    return "/".join(parts)


def _name(args: Mapping[str, Any], key: str, what: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not _NAME.match(value) or value == "." or ".." in value:
        raise client.WordPressError(
            f"{key} must be {what} (letters, digits, '.', '_' and '-'; got {value!r}).",
            code=f"bad_{key}",
        )
    return value


# --- users ----------------------------------------------------------------------


async def wordpress_list_users(args: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"context": "edit", **_paging(args)}
    if args.get("search") is not None:
        params["search"] = args["search"]
    if args.get("role"):
        params["roles"] = args["role"]
    page = await client.request("GET", "/wp/v2/users", params=params)
    return _listing(page, _user)


async def wordpress_create_user(args: Mapping[str, Any]) -> dict[str, Any]:
    for key in ("username", "email"):
        if not isinstance(args.get(key), str) or not args[key].strip():
            raise client.WordPressError(f"{key} is required.", code=f"no_{key}")
    if "password" in args:
        raise client.WordPressError(
            "This tool does not take a password: a random one is set and never shown, and the "
            "person sets their own through WordPress's 'Lost your password?' link.",
            code="password_refused",
        )
    body: dict[str, Any] = {
        k: args[k] for k in ("username", "email", "name", "roles") if args.get(k) is not None
    }
    # A password nobody sees: the new user sets their own through the reset link.
    body["password"] = secrets.token_urlsafe(24)
    page = await client.request("POST", "/wp/v2/users", json=body)
    return _record(_user(page.data))


async def wordpress_update_user(args: Mapping[str, Any]) -> dict[str, Any]:
    if "password" in args:
        raise client.WordPressError(
            "Changing a password is not supported by this tool. Use the WordPress admin "
            "(Users > Lost your password?) instead.",
            code="password_refused",
        )
    user_id = _record_id(args)
    body = {k: args[k] for k in _USER_FIELDS if args.get(k) is not None}
    if not body:
        raise client.WordPressError("Nothing to update: pass at least one field.", code="no_fields")
    page = await client.request("POST", f"/wp/v2/users/{user_id}", json=body)
    return _record(_user(page.data))


async def wordpress_delete_user(args: Mapping[str, Any]) -> dict[str, Any]:
    user_id = _record_id(args)
    reassign = args.get("reassign")
    if isinstance(reassign, bool) or not isinstance(reassign, int) or reassign < 1:
        raise client.WordPressError(
            "reassign is required: the id of the user who takes over the deleted user's posts.",
            code="no_reassign",
        )
    page = await client.request(
        "DELETE", f"/wp/v2/users/{user_id}", params={"force": "true", "reassign": reassign}
    )
    return {"deleted": True, "user": _user(page.data)}


# --- menus ----------------------------------------------------------------------


def _menu_item(item: Any) -> Any:
    item = shaping.slim(item)
    if not isinstance(item, Mapping):
        return item
    keep = ("id", "title", "url", "menu_order", "parent", "type", "object", "object_id", "target")
    out = {k: item[k] for k in keep if k in item}
    if "title" in out:
        out["title"] = shaping.text(out["title"])
    return out


def _is_full(page: client.Page, data: Any) -> bool:
    """True when the 100-item cap may have cut the list."""
    count = len(data) if isinstance(data, list) else 0
    return count >= 100 or (page.total_pages or 1) > 1


async def wordpress_list_menus(args: Mapping[str, Any]) -> dict[str, Any]:
    try:
        menu_page = await client.request("GET", "/wp/v2/menus", params={"per_page": 100})
        menus = menu_page.data
    except client.WordPressError as exc:
        if _is_no_route(exc):
            raise client.WordPressError(
                "menus need WordPress 5.9 or newer (or a block theme): this site has no "
                "menus route.",
                code=exc.code,
                status=exc.status,
            ) from exc
        raise
    result = []
    truncated = _is_full(menu_page, menus)
    for menu in menus if isinstance(menus, list) else []:
        item_page = await client.request(
            "GET", "/wp/v2/menu-items", params={"menus": menu.get("id"), "per_page": 100}
        )
        items = item_page.data if isinstance(item_page.data, list) else []
        items_full = _is_full(item_page, items)
        truncated = truncated or items_full
        result.append(
            {
                **({"truncated": True} if items_full else {}),
                "id": menu.get("id"),
                "name": menu.get("name"),
                "slug": menu.get("slug"),
                "items": [_menu_item(i) for i in items],
            }
        )
    return {"menus": result, **({"truncated": True} if truncated else {})}


async def wordpress_update_menu_item(args: Mapping[str, Any]) -> dict[str, Any]:
    item_id = _record_id(args)
    body = {k: args[k] for k in _MENU_ITEM_FIELDS if args.get(k) is not None}
    if not body:
        raise client.WordPressError("Nothing to update: pass at least one field.", code="no_fields")
    page = await client.request("POST", f"/wp/v2/menu-items/{item_id}", json=body)
    return _record(_menu_item(page.data))


# --- plugins --------------------------------------------------------------------


def _plugin(item: Any) -> Any:
    item = shaping.slim(item)
    if not isinstance(item, Mapping):
        return item
    keep = ("plugin", "name", "status", "version", "author", "plugin_uri", "network_only")
    return {k: item[k] for k in keep if k in item}


async def wordpress_list_plugins(args: Mapping[str, Any]) -> dict[str, Any]:
    params = {"status": args["status"]} if args.get("status") else None
    page = await client.request("GET", "/wp/v2/plugins", params=params)
    return _listing(page, _plugin)


async def wordpress_install_plugin(args: Mapping[str, Any]) -> dict[str, Any]:
    slug = _name(args, "slug", "a wordpress.org plugin slug")
    if "activate" in args:
        raise client.WordPressError(
            "wordpress_install_plugin always installs inactive. Activate it with "
            "wordpress_activate_plugin as a separate step.",
            code="activate_refused",
        )
    page = await client.request("POST", "/wp/v2/plugins", json={"slug": slug, "status": "inactive"})
    return _record(_plugin(page.data))


async def _set_plugin_status(args: Mapping[str, Any], status: str) -> dict[str, Any]:
    plugin = _plugin_id(args)
    page = await client.request("POST", f"/wp/v2/plugins/{plugin}", json={"status": status})
    return _record(_plugin(page.data))


async def wordpress_activate_plugin(args: Mapping[str, Any]) -> dict[str, Any]:
    return await _set_plugin_status(args, "active")


async def wordpress_deactivate_plugin(args: Mapping[str, Any]) -> dict[str, Any]:
    return await _set_plugin_status(args, "inactive")


async def wordpress_delete_plugin(args: Mapping[str, Any]) -> dict[str, Any]:
    plugin = _plugin_id(args)
    page = await client.request("DELETE", f"/wp/v2/plugins/{plugin}")
    return {"deleted": True, "plugin": _plugin(page.data)}


# --- themes ---------------------------------------------------------------------


def _theme(item: Any) -> Any:
    item = shaping.slim(item)
    if not isinstance(item, Mapping):
        return item
    keep = ("stylesheet", "template", "name", "status", "version", "author")
    out = {k: item[k] for k in keep if k in item}
    for key in ("name", "author"):
        if isinstance(out.get(key), Mapping):
            out[key] = shaping.text(out[key])
    return out


async def wordpress_list_themes(args: Mapping[str, Any]) -> dict[str, Any]:
    params = {"status": args["status"]} if args.get("status") else None
    page = await client.request("GET", "/wp/v2/themes", params=params)
    return _listing(page, _theme)


async def wordpress_activate_theme(args: Mapping[str, Any]) -> dict[str, Any]:
    stylesheet = _name(args, "stylesheet", "a theme's stylesheet from wordpress_list_themes")
    try:
        page = await client.request(
            "POST", f"/wp/v2/themes/{stylesheet}", json={"status": "active"}
        )
    except client.WordPressError as exc:
        if exc.code == _NO_ROUTE:
            raise client.WordPressError(
                "This WordPress version cannot activate themes over the REST API; activate "
                "the theme in the WordPress admin (Appearance > Themes).",
                code=exc.code,
                status=exc.status,
            ) from exc
        raise
    return _record(_theme(page.data))


# --- settings -------------------------------------------------------------------


async def wordpress_get_settings(args: Mapping[str, Any]) -> dict[str, Any]:
    page = await client.request("GET", "/wp/v2/settings")
    return dict(page.data) if isinstance(page.data, Mapping) else {}


async def wordpress_update_settings(args: Mapping[str, Any]) -> dict[str, Any]:
    settings = args.get("settings")
    if not isinstance(settings, Mapping) or not settings:
        raise client.WordPressError(
            "settings must be a non-empty object of setting names and values.",
            code="no_settings",
        )
    client.check_fields(settings, "settings")
    page = await client.request("POST", "/wp/v2/settings", json=dict(settings))
    return dict(page.data) if isinstance(page.data, Mapping) else {}


# --- tool definitions -----------------------------------------------------------

_USER_ID = {"type": "integer", "description": "User id."}
_PLUGIN_PROP = {
    "type": "string",
    "description": "Plugin id from wordpress_list_plugins, e.g. 'akismet/akismet'.",
}
_USER_PROPS: dict[str, Any] = {
    "name": {"type": "string", "description": "Display name."},
    "email": {"type": "string"},
    "roles": {"type": "array", "items": {"type": "string"}},
}

TOOLS: list[Tool] = [
    Tool(
        name="wordpress_list_users",
        description="List users with their roles, one page at a time (default 20, max 100).",
        input_schema=_schema({"search": {"type": "string"}, "role": {"type": "string"}, **_PAGING}),
    ),
    Tool(
        name="wordpress_create_user",
        description=(
            "Create a user. A random password is set and never shown; the person sets their own "
            "through WordPress's 'Lost your password?' link. This tool takes no password."
        ),
        input_schema=_schema(
            {
                "username": {"type": "string"},
                **_USER_PROPS,
            },
            ["username", "email"],
        ),
    ),
    Tool(
        name="wordpress_update_user",
        description=(
            "Change a user's name, email, roles or profile fields. It cannot change a password."
        ),
        input_schema=_schema(
            {
                "id": _USER_ID,
                **_USER_PROPS,
                "first_name": {"type": "string"},
                "last_name": {"type": "string"},
                "nickname": {"type": "string"},
                "description": {"type": "string"},
                "url": {"type": "string"},
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_delete_user",
        description=(
            "Delete a user permanently (cannot be undone). Their content moves to the user "
            "given in reassign."
        ),
        input_schema=_schema(
            {
                "id": _USER_ID,
                "reassign": {
                    "type": "integer",
                    "description": "Id of the user who takes over the content.",
                },
            },
            ["id", "reassign"],
        ),
    ),
    Tool(
        name="wordpress_list_menus",
        description="List the navigation menus with their items. Needs WordPress 5.9 or newer.",
        input_schema=_schema({}),
    ),
    Tool(
        name="wordpress_update_menu_item",
        description="Change a menu item's title, url, order or parent. Takes effect on the site.",
        input_schema=_schema(
            {
                "id": {"type": "integer", "description": "Menu item id."},
                "title": {"type": "string"},
                "url": {"type": "string"},
                "menu_order": {"type": "integer"},
                "parent": {"type": "integer", "description": "Parent menu item id (0 for none)."},
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_list_plugins",
        description="List the installed plugins with their ids, status and version.",
        input_schema=_schema({"status": {"type": "string", "enum": ["active", "inactive"]}}),
    ),
    Tool(
        name="wordpress_install_plugin",
        description=(
            "Install a plugin from wordpress.org by slug. It is always installed inactive; "
            "activating it is a separate, separately approved step with wordpress_activate_plugin."
        ),
        input_schema=_schema(
            {
                "slug": {"type": "string", "description": "wordpress.org plugin slug."},
            },
            ["slug"],
        ),
    ),
    Tool(
        name="wordpress_activate_plugin",
        description="Activate an installed plugin. It starts running on the site.",
        input_schema=_schema({"plugin": _PLUGIN_PROP}, ["plugin"]),
    ),
    Tool(
        name="wordpress_deactivate_plugin",
        description="Deactivate a plugin; its features stop working on the site.",
        input_schema=_schema({"plugin": _PLUGIN_PROP}, ["plugin"]),
    ),
    Tool(
        name="wordpress_delete_plugin",
        description="Delete an inactive plugin and its files permanently (cannot be undone).",
        input_schema=_schema({"plugin": _PLUGIN_PROP}, ["plugin"]),
    ),
    Tool(
        name="wordpress_list_themes",
        description="List the installed themes with their stylesheet, status and version.",
        input_schema=_schema({"status": {"type": "string", "enum": ["active", "inactive"]}}),
    ),
    Tool(
        name="wordpress_activate_theme",
        description=(
            "Switch the site to another installed theme; the whole look changes. WordPress "
            "core's REST API cannot activate themes: this only works where a plugin adds that "
            "route, otherwise it returns a readable error."
        ),
        input_schema=_schema(
            {"stylesheet": {"type": "string", "description": "Theme stylesheet (its folder)."}},
            ["stylesheet"],
        ),
    ),
    Tool(
        name="wordpress_get_settings",
        description="Read the site settings (title, tagline, timezone, reading options, ...).",
        input_schema=_schema({}),
    ),
    Tool(
        name="wordpress_update_settings",
        description="Change site settings, e.g. {'title': 'New name'}. Takes effect on the site.",
        input_schema=_schema(
            {
                "settings": {
                    "type": "object",
                    "description": "Setting names and their new values.",
                }
            },
            ["settings"],
        ),
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "wordpress_list_users": wordpress_list_users,
    "wordpress_create_user": wordpress_create_user,
    "wordpress_update_user": wordpress_update_user,
    "wordpress_delete_user": wordpress_delete_user,
    "wordpress_list_menus": wordpress_list_menus,
    "wordpress_update_menu_item": wordpress_update_menu_item,
    "wordpress_list_plugins": wordpress_list_plugins,
    "wordpress_install_plugin": wordpress_install_plugin,
    "wordpress_activate_plugin": wordpress_activate_plugin,
    "wordpress_deactivate_plugin": wordpress_deactivate_plugin,
    "wordpress_delete_plugin": wordpress_delete_plugin,
    "wordpress_list_themes": wordpress_list_themes,
    "wordpress_activate_theme": wordpress_activate_theme,
    "wordpress_get_settings": wordpress_get_settings,
    "wordpress_update_settings": wordpress_update_settings,
}
