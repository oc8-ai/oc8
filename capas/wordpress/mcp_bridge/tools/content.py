"""Posts, pages and other content: search, read, draft, publish, delete."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp.types import Tool

from .. import client, shaping

_POST_TYPE = re.compile(r"^[a-z0-9_-]+$")
_DRAFT_STATUSES = ("draft", "pending", "private")
#: statuses of an approved publication: live, or scheduled to go live
_APPROVED = ("publish", "future")
_LIST_STATUSES = ("publish", "future", "draft", "pending", "private", "trash", "any")
_DEFAULT_PER_PAGE = 20
_MAX_PER_PAGE = 100
#: tool argument -> REST field, for the fields a write may carry
_WRITE_FIELDS = (
    "title",
    "content",
    "excerpt",
    "status",
    "date",
    "slug",
    "categories",
    "tags",
    "parent",
    "featured_media",
    "meta",
)


#: rest_bases of the content types, from GET /wp/v2/types; fetched once per process.
_content_bases: frozenset[str] | None = None


def _is_content_type(slug: str) -> bool:
    """Media has its own tools; the wp_* types (templates, template parts, global
    styles, navigation, fonts) are site design, except reusable blocks."""
    if slug == "attachment":
        return False
    return not slug.startswith("wp_") or slug == "wp_block"


async def _content_rest_bases() -> frozenset[str]:
    global _content_bases
    if _content_bases is None:
        types = (await client.request("GET", "/wp/v2/types")).data
        bases: set[str] = set()
        if isinstance(types, Mapping):
            for slug, item in types.items():
                if _is_content_type(str(slug)):
                    bases.add(str((item or {}).get("rest_base") or slug))
        _content_bases = frozenset(bases)
    return _content_bases


async def _post_type(args: Mapping[str, Any]) -> str:
    value = args.get("post_type", "posts")
    if not isinstance(value, str) or not _POST_TYPE.match(value):
        raise client.WordPressError(
            f"post_type must be a rest_base such as 'posts' or 'pages' (got {value!r}). "
            "wordpress_site_info lists them.",
            code="bad_post_type",
        )
    allowed = await _content_rest_bases()
    if value not in allowed:
        raise client.WordPressError(
            f"post_type {value!r} is not a content type of this site. Allowed rest_bases: "
            f"{', '.join(sorted(allowed))}.",
            code="bad_post_type",
        )
    return value


def _post_id(args: Mapping[str, Any]) -> int:
    value = args.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise client.WordPressError("id must be a positive integer.", code="bad_id")
    return value


def _paging(args: Mapping[str, Any]) -> dict[str, int]:
    per_page = args.get("per_page") or _DEFAULT_PER_PAGE
    return {
        "page": max(int(args.get("page") or 1), 1),
        "per_page": min(max(int(per_page), 1), _MAX_PER_PAGE),
    }


def _write_body(args: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON body of a create or update: only what the agent set, with the
    status limited to the non-publishing ones."""
    body = {name: args[name] for name in _WRITE_FIELDS if args.get(name) is not None}
    status = body.get("status")
    if status == "publish":
        raise client.WordPressError(
            "This tool never publishes. Save a draft, then publish it with wordpress_publish_post.",
            code="publish_refused",
        )
    if status == "future":
        raise client.WordPressError(
            "This tool never schedules. Schedule a post with wordpress_publish_post and a "
            "future date.",
            code="schedule_refused",
        )
    if status is not None and status not in _DRAFT_STATUSES:
        raise client.WordPressError(
            f"status must be one of {', '.join(_DRAFT_STATUSES)} (got {status!r}).",
            code="bad_status",
        )
    return body


def _listing(page: client.Page, shape: Callable[[Any], Any]) -> dict[str, Any]:
    items = page.data if isinstance(page.data, list) else []
    return {
        "items": [shape(item) for item in items],
        "total": page.total if page.total is not None else len(items),
        "total_pages": page.total_pages if page.total_pages is not None else 1,
    }


async def wordpress_search(args: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"search": args.get("search"), **_paging(args)}
    for name in ("type", "subtype"):
        if args.get(name):
            params[name] = args[name]
    page = await client.request("GET", "/wp/v2/search", params=params)
    return _listing(page, shaping.slim)


async def wordpress_list_posts(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type = await _post_type(args)
    params: dict[str, Any] = {"context": "edit", **_paging(args)}
    for name in ("status", "search", "author", "after", "before"):
        if args.get(name) is not None:
            params[name] = args[name]
    for name in ("categories", "tags"):
        value = args.get(name)
        if value:
            params[name] = ",".join(str(v) for v in value)
    page = await client.request("GET", f"/wp/v2/{post_type}", params=params)
    full = bool(args.get("full"))
    return _listing(page, lambda item: shaping.post(shaping.slim(item), full=full))


async def wordpress_get_post(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type, post_id = await _post_type(args), _post_id(args)
    page = await client.request("GET", f"/wp/v2/{post_type}/{post_id}", params={"context": "edit"})
    return shaping.post(shaping.slim(page.data), full=bool(args.get("full")))


async def wordpress_create_post(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type = await _post_type(args)
    body = _write_body(args)
    body.setdefault("status", "draft")
    page = await client.request("POST", f"/wp/v2/{post_type}", json=body)
    return shaping.post(shaping.slim(page.data))


async def _current_status(post_type: str, post_id: int) -> str | None:
    page = await client.request("GET", f"/wp/v2/{post_type}/{post_id}", params={"context": "edit"})
    return page.data.get("status") if isinstance(page.data, Mapping) else None


async def _update(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type, post_id = await _post_type(args), _post_id(args)
    body = _write_body(args)
    if not body:
        raise client.WordPressError("Nothing to update: pass at least one field.", code="no_fields")
    page = await client.request("POST", f"/wp/v2/{post_type}/{post_id}", json=body)
    return shaping.post(shaping.slim(page.data))


async def wordpress_update_post(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type, post_id = await _post_type(args), _post_id(args)
    _write_body(args)  # refuse a bad write before reading anything
    status = await _current_status(post_type, post_id)
    if status in _APPROVED:
        raise client.WordPressError(
            f"Post {post_id} is {status} (live or scheduled). Edit it with "
            "wordpress_update_published_post instead.",
            code="published_target",
        )
    return await _update(args)


async def wordpress_update_published_post(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type, post_id = await _post_type(args), _post_id(args)
    _write_body(args)
    status = await _current_status(post_type, post_id)
    if status not in _APPROVED:
        raise client.WordPressError(
            f"Post {post_id} is not published or scheduled (status {status!r}). Edit it with "
            "wordpress_update_post instead.",
            code="not_published",
        )
    return await _update(args)


def _is_future(value: str) -> bool:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise client.WordPressError(
            f"date must be an ISO 8601 date-time (got {value!r}).", code="bad_date"
        ) from None
    if moment.tzinfo is None:
        # WordPress reads a naive date in the site's time zone, which is not
        # known here: call it future only if it is future in every zone.
        return moment > datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=14)
    return moment > datetime.now(UTC)


async def wordpress_publish_post(args: Mapping[str, Any]) -> dict[str, Any]:
    post_type, post_id = await _post_type(args), _post_id(args)
    body: dict[str, Any] = {"status": "publish"}
    date = args.get("date")
    if date:
        body["date"] = date
        if _is_future(date):
            body["status"] = "future"
    page = await client.request("POST", f"/wp/v2/{post_type}/{post_id}", json=body)
    return shaping.post(shaping.slim(page.data))


async def wordpress_delete_post(args: Mapping[str, Any]) -> Any:
    post_type, post_id = await _post_type(args), _post_id(args)
    force = bool(args.get("force", False))
    page = await client.request(
        "DELETE",
        f"/wp/v2/{post_type}/{post_id}",
        params={"force": "true" if force else "false"},
    )
    data = shaping.slim(page.data)
    if isinstance(data, Mapping) and isinstance(data.get("previous"), Mapping):
        data = data["previous"]
    if isinstance(data, Mapping) and "id" in data:
        data = shaping.post(data)
    return {"deleted": force, "trashed": not force, "post": data}


_POST_TYPE_PROP = {
    "type": "string",
    "description": (
        "REST base of the content type: 'posts' (default), 'pages', or a custom type's rest_base "
        "from wordpress_site_info."
    ),
}
_PAGING = {
    "page": {"type": "integer", "description": "Page number, from 1."},
    "per_page": {"type": "integer", "description": "Items per page (default 20, max 100)."},
}
_WRITE_PROPS: dict[str, Any] = {
    "title": {"type": "string"},
    "content": {"type": "string", "description": "Body (block or classic HTML)."},
    "excerpt": {"type": "string"},
    "status": {
        "type": "string",
        "enum": list(_DRAFT_STATUSES),
        "description": "draft, pending or private. Never publish or future.",
    },
    "date": {"type": "string", "description": "ISO 8601 date-time, e.g. 2026-09-01T09:00:00."},
    "slug": {"type": "string"},
    "categories": {"type": "array", "items": {"type": "integer"}, "description": "Category ids."},
    "tags": {"type": "array", "items": {"type": "integer"}, "description": "Tag ids."},
    "parent": {"type": "integer", "description": "Parent post id (pages)."},
    "featured_media": {"type": "integer", "description": "Media id of the featured image."},
    "meta": {"type": "object", "description": "Registered meta fields to set."},
}


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


_ID = {"type": "integer", "description": "Post id."}

TOOLS: list[Tool] = [
    Tool(
        name="wordpress_search",
        description=(
            "Search the whole site across posts, pages and other types. Returns one page of id, "
            "title, url, type and subtype, with total and total_pages."
        ),
        input_schema=_schema(
            {
                "search": {"type": "string"},
                "type": {"type": "string", "description": "post, term or post-format."},
                "subtype": {"type": "string", "description": "e.g. page, post, category."},
                **_PAGING,
            },
            ["search"],
        ),
    ),
    Tool(
        name="wordpress_list_posts",
        description=(
            "List posts, pages or any content type, one page at a time (default 20, max 100) with "
            "total and total_pages. Bodies are cut; use wordpress_get_post or full=true for whole "
            "text."
        ),
        input_schema=_schema(
            {
                "post_type": _POST_TYPE_PROP,
                "status": {"type": "string", "enum": list(_LIST_STATUSES)},
                "search": {"type": "string"},
                "author": {"type": "integer", "description": "Author user id."},
                "categories": {"type": "array", "items": {"type": "integer"}},
                "tags": {"type": "array", "items": {"type": "integer"}},
                "after": {"type": "string", "description": "ISO 8601: only newer than this."},
                "before": {"type": "string", "description": "ISO 8601: only older than this."},
                **_PAGING,
                "full": {"type": "boolean", "description": "Return whole bodies."},
            }
        ),
    ),
    Tool(
        name="wordpress_get_post",
        description="Read one post, page or custom-type item with its raw content.",
        input_schema=_schema(
            {
                "post_type": _POST_TYPE_PROP,
                "id": _ID,
                "full": {"type": "boolean", "description": "Do not cut a long body."},
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_create_post",
        description=(
            "Create a post or page. It creates a draft; publish with wordpress_publish_post. Status"
            " may be draft, pending or private, never publish or future (schedule with "
            "wordpress_publish_post and a future date)."
        ),
        input_schema=_schema({"post_type": _POST_TYPE_PROP, **_WRITE_PROPS}, ["title"]),
    ),
    Tool(
        name="wordpress_update_post",
        description=(
            "Edit a post that is NOT published or scheduled (draft, pending, private). Only the "
            "fields you pass change. Refuses a live or scheduled post: use "
            "wordpress_update_published_post for that."
        ),
        input_schema=_schema({"post_type": _POST_TYPE_PROP, "id": _ID, **_WRITE_PROPS}, ["id"]),
    ),
    Tool(
        name="wordpress_update_published_post",
        description=(
            "Edit a post that is published or scheduled, which changes the live site. Only the "
            "fields you pass change. Setting status to draft, pending or private takes the post "
            "offline. Refuses a post that is neither: use wordpress_update_post for that."
        ),
        input_schema=_schema({"post_type": _POST_TYPE_PROP, "id": _ID, **_WRITE_PROPS}, ["id"]),
    ),
    Tool(
        name="wordpress_publish_post",
        description=(
            "Publish a post now, or schedule it when date is in the future (status becomes future)."
            " This makes content public. Send date as an ISO 8601 date-time in the site's local "
            "time (WordPress reads it in the site time zone)."
        ),
        input_schema=_schema(
            {
                "post_type": _POST_TYPE_PROP,
                "id": _ID,
                "date": {"type": "string", "description": "Optional ISO 8601 publish date-time."},
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_delete_post",
        description=(
            "Move a post to the trash (recoverable). With force=true it is deleted permanently and "
            "cannot be recovered."
        ),
        input_schema=_schema(
            {
                "post_type": _POST_TYPE_PROP,
                "id": _ID,
                "force": {"type": "boolean", "description": "Delete permanently (default false)."},
            },
            ["id"],
        ),
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "wordpress_search": wordpress_search,
    "wordpress_list_posts": wordpress_list_posts,
    "wordpress_get_post": wordpress_get_post,
    "wordpress_create_post": wordpress_create_post,
    "wordpress_update_post": wordpress_update_post,
    "wordpress_update_published_post": wordpress_update_published_post,
    "wordpress_publish_post": wordpress_publish_post,
    "wordpress_delete_post": wordpress_delete_post,
}
