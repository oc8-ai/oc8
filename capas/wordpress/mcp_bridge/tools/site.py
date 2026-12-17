"""Site tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.types import Tool

from .. import client


def _rest_bases(data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        return {}
    return {slug: (item or {}).get("rest_base") or slug for slug, item in data.items()}


async def wordpress_site_info(args: Mapping[str, Any]) -> dict[str, Any]:
    root = (await client.request("GET", "/")).data or {}
    me = (await client.request("GET", "/wp/v2/users/me", params={"context": "edit"})).data or {}
    types = (await client.request("GET", "/wp/v2/types")).data
    taxonomies = (await client.request("GET", "/wp/v2/taxonomies")).data
    result: dict[str, Any] = {
        "name": root.get("name"),
        "url": root.get("url"),
        "description": root.get("description"),
        "current_user": {
            "id": me.get("id"),
            "name": me.get("name"),
            "roles": me.get("roles") or [],
        },
        "namespaces": root.get("namespaces") or [],
        "post_types": _rest_bases(types),
        "taxonomies": _rest_bases(taxonomies),
    }
    version = root.get("version") or root.get("wp_version")
    if version:
        result["wordpress_version"] = version
    return result


TOOLS: list[Tool] = [
    Tool(
        name="wordpress_site_info",
        description=(
            "Describe the connected WordPress site: name, url, description, WordPress "
            "version (when exposed), the current user and roles, the REST namespaces "
            "(which plugins expose an API), and the post types and taxonomies with the "
            "rest_base to pass as post_type to the content tools. Call this first."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "wordpress_site_info": wordpress_site_info,
}
