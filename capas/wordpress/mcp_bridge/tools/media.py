"""Media library, comments and taxonomy terms."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.types import Tool

from .. import client, shaping
from ._common import _PAGING, _listing, _paging, _record, _record_id, _schema

MAX_FILE_BYTES = 25 * 1024 * 1024
_FORBIDDEN_MIME = ("multipart/", "application/x-www-form-urlencoded")
#: the moderation actions and the comment status each one sets
_ACTIONS = {"approve": "approved", "hold": "hold", "spam": "spam", "trash": "trash"}
_COMMENT_STATUSES = ("approved", "hold", "spam", "trash", "all")
_TERM_FIELDS = ("name", "slug", "description", "parent")

#: rest_bases of the taxonomies, from GET /wp/v2/taxonomies; fetched once per process.
_term_bases: frozenset[str] | None = None
#: Navigation menus are the `nav_menu` taxonomy (rest_base `menus`, WordPress
#: 5.9+): the term tools would otherwise create, rename and delete live menus.
_NOT_TERMS = frozenset({"nav_menu", "menus"})
#: A commenter's personal data. WordPress answers a comment write in the edit
#: context whatever was asked, so every comment tool drops these.
_COMMENTER_FIELDS = frozenset({"author_email", "author_ip", "author_user_agent"})


async def _taxonomy_bases() -> frozenset[str]:
    global _term_bases
    if _term_bases is None:
        taxonomies = (await client.request("GET", "/wp/v2/taxonomies")).data
        bases: set[str] = set()
        if isinstance(taxonomies, Mapping):
            for slug, item in taxonomies.items():
                base = str((item or {}).get("rest_base") or slug)
                if str(slug) not in _NOT_TERMS and base not in _NOT_TERMS:
                    bases.add(base)
        _term_bases = frozenset(bases)
    return _term_bases


async def _taxonomy(args: Mapping[str, Any]) -> str:
    value = args.get("taxonomy", "categories")
    allowed = await _taxonomy_bases()
    if not isinstance(value, str) or value not in allowed:
        raise client.WordPressError(
            f"taxonomy must be a rest_base of this site's taxonomies, such as 'categories' or "
            f"'tags' (got {value!r}). Allowed: {', '.join(sorted(allowed))}.",
            code="bad_taxonomy",
        )
    return value


def _file_argument(value: Any) -> tuple[str, bytes, str]:
    """The file core put in place of a run-file id (`x-oc8-file`): name, bytes, mime type."""
    if not isinstance(value, Mapping) or not value.get("content_base64"):
        raise client.WordPressError(
            "`file` must be the id of a file of this run (from a tool that returned one, "
            "or write_output_file).",
            code="bad_file",
        )
    try:
        data = base64.b64decode(str(value["content_base64"]), validate=True)
    except (binascii.Error, ValueError):
        raise client.WordPressError("The file could not be read.", code="bad_file") from None
    if not data:
        raise client.WordPressError("The file is empty.", code="bad_file")
    if len(data) > MAX_FILE_BYTES:
        raise client.WordPressError(
            f"The file is {len(data) // (1024 * 1024)} MB; at most "
            f"{MAX_FILE_BYTES // (1024 * 1024)} MB is uploaded.",
            code="bad_file",
        )
    mime = re.sub(r"[\x00-\x1f\x7f]", "", str(value.get("mime_type") or "")).strip()[:100]
    if not mime:
        if value.get("mime_type"):
            raise client.WordPressError(
                "The file's mime type is empty once control characters are removed.",
                code="bad_mime",
            )
        mime = "application/octet-stream"
    if mime.lower().startswith(_FORBIDDEN_MIME):
        raise client.WordPressError(
            f"The file's mime type {mime!r} cannot be uploaded as media.",
            code="bad_mime",
        )
    return _safe_filename(value.get("name")), data, mime


def _safe_filename(name: Any) -> str:
    """No quotes, CR/LF, control characters or path parts: the name goes into a header."""
    text = re.sub(r"[\x00-\x1f\x7f]", "", str(name or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1].replace('"', "").replace("'", "").strip()
    return text[:200] or "file"


def _shape(item: Any) -> Any:
    return shaping.slim(item)


def _without_commenter(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _without_commenter(v) for k, v in value.items() if k not in _COMMENTER_FIELDS}
    if isinstance(value, list | tuple):
        return [_without_commenter(item) for item in value]
    return value


def _comment(item: Any) -> Any:
    """A comment without its author's email, IP address and user agent, at any depth."""
    return _without_commenter(shaping.slim(item))


# --- media ----------------------------------------------------------------------


async def wordpress_list_media(args: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {**_paging(args)}
    for name in ("search", "media_type", "mime_type", "parent"):
        if args.get(name) is not None:
            params[name] = args[name]
    page = await client.request("GET", "/wp/v2/media", params=params)
    return _listing(page, _shape)


async def wordpress_upload_media(args: Mapping[str, Any]) -> dict[str, Any]:
    name, data, mime = _file_argument(args.get("file"))
    page = await client.request(
        "POST",
        "/wp/v2/media",
        content=data,
        headers={
            "Content-Type": mime,
            "Content-Disposition": f'attachment; filename="{name}"',
        },
    )
    created = page.data if isinstance(page.data, Mapping) else {}
    body = {k: args[k] for k in ("title", "alt_text", "caption") if args.get(k) is not None}
    if body and created.get("id") is not None:
        try:
            page = await client.request("POST", f"/wp/v2/media/{created['id']}", json=body)
        except client.WordPressError as exc:
            raise client.WordPressError(
                f"The file was uploaded as media id {created['id']}, but setting its title, "
                f"alt text or caption failed: {exc} Do not upload again; set them with "
                f"wordpress_update_media on id {created['id']}.",
                code=exc.code,
                status=exc.status,
            ) from exc
    return _record(_shape(page.data))


async def wordpress_update_media(args: Mapping[str, Any]) -> dict[str, Any]:
    media_id = _record_id(args)
    body = {
        k: args[k]
        for k in ("title", "alt_text", "caption", "description")
        if args.get(k) is not None
    }
    if not body:
        raise client.WordPressError("Nothing to update: pass at least one field.", code="no_fields")
    page = await client.request("POST", f"/wp/v2/media/{media_id}", json=body)
    return _record(_shape(page.data))


async def wordpress_delete_media(args: Mapping[str, Any]) -> dict[str, Any]:
    media_id = _record_id(args)
    page = await client.request("DELETE", f"/wp/v2/media/{media_id}", params={"force": "true"})
    return {"deleted": True, "media": _shape(page.data)}


# --- comments -------------------------------------------------------------------


async def wordpress_list_comments(args: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"context": "view", **_paging(args)}
    for name in ("post", "status", "search"):
        if args.get(name) is not None:
            params[name] = args[name]
    page = await client.request("GET", "/wp/v2/comments", params=params)
    return _listing(page, _comment)


async def wordpress_moderate_comment(args: Mapping[str, Any]) -> dict[str, Any]:
    comment_id = _record_id(args)
    action = args.get("action")
    if action not in _ACTIONS:
        raise client.WordPressError(
            f"action must be one of {', '.join(_ACTIONS)} (got {action!r}).",
            code="bad_action",
        )
    page = await client.request(
        "POST", f"/wp/v2/comments/{comment_id}", json={"status": _ACTIONS[action]}
    )
    return _record(_comment(page.data))


async def wordpress_reply_comment(args: Mapping[str, Any]) -> dict[str, Any]:
    comment_id = _record_id(args)
    content = args.get("content")
    if not isinstance(content, str) or not content.strip():
        raise client.WordPressError("content must be a non-empty string.", code="no_content")
    parent = (await client.request("GET", f"/wp/v2/comments/{comment_id}")).data
    post = parent.get("post") if isinstance(parent, Mapping) else None
    if not isinstance(post, int) or isinstance(post, bool):
        raise client.WordPressError(
            f"Comment {comment_id} has no post to reply under.", code="no_post"
        )
    page = await client.request(
        "POST",
        "/wp/v2/comments",
        json={"post": post, "parent": comment_id, "content": content},
    )
    return _record(_comment(page.data))


async def wordpress_delete_comment(args: Mapping[str, Any]) -> dict[str, Any]:
    comment_id = _record_id(args)
    force = bool(args.get("force", False))
    page = await client.request(
        "DELETE",
        f"/wp/v2/comments/{comment_id}",
        params={"force": "true" if force else "false"},
    )
    return {"deleted": force, "trashed": not force, "comment": _comment(page.data)}


# --- terms ----------------------------------------------------------------------


async def wordpress_list_terms(args: Mapping[str, Any]) -> dict[str, Any]:
    taxonomy = await _taxonomy(args)
    params: dict[str, Any] = {**_paging(args)}
    if args.get("search") is not None:
        params["search"] = args["search"]
    page = await client.request("GET", f"/wp/v2/{taxonomy}", params=params)
    return _listing(page, _shape)


def _term_body(args: Mapping[str, Any]) -> dict[str, Any]:
    return {name: args[name] for name in _TERM_FIELDS if args.get(name) is not None}


async def wordpress_create_term(args: Mapping[str, Any]) -> dict[str, Any]:
    taxonomy = await _taxonomy(args)
    if not args.get("name"):
        raise client.WordPressError("name is required.", code="no_name")
    page = await client.request("POST", f"/wp/v2/{taxonomy}", json=_term_body(args))
    return _record(_shape(page.data))


async def wordpress_update_term(args: Mapping[str, Any]) -> dict[str, Any]:
    taxonomy, term_id = await _taxonomy(args), _record_id(args)
    body = _term_body(args)
    if not body:
        raise client.WordPressError("Nothing to update: pass at least one field.", code="no_fields")
    page = await client.request("POST", f"/wp/v2/{taxonomy}/{term_id}", json=body)
    return _record(_shape(page.data))


async def wordpress_delete_term(args: Mapping[str, Any]) -> dict[str, Any]:
    taxonomy, term_id = await _taxonomy(args), _record_id(args)
    page = await client.request("DELETE", f"/wp/v2/{taxonomy}/{term_id}", params={"force": "true"})
    return {"deleted": True, "term": _shape(page.data)}


# --- tool definitions -----------------------------------------------------------

_TAXONOMY_PROP = {
    "type": "string",
    "description": (
        "REST base of the taxonomy: 'categories' (default), 'tags', or a custom taxonomy's "
        "rest_base. wordpress_site_info lists them."
    ),
}
_MEDIA_ID = {"type": "integer", "description": "Media id."}
_COMMENT_ID = {"type": "integer", "description": "Comment id."}
_TERM_ID = {"type": "integer", "description": "Term id."}
_TERM_PROPS: dict[str, Any] = {
    "name": {"type": "string"},
    "slug": {"type": "string"},
    "description": {"type": "string"},
    "parent": {
        "type": "integer",
        "description": "Parent term id (hierarchical taxonomies).",
    },
}

TOOLS: list[Tool] = [
    Tool(
        name="wordpress_list_media",
        description="List the media library, one page at a time (default 20, max 100).",
        input_schema=_schema(
            {
                "search": {"type": "string"},
                "media_type": {
                    "type": "string",
                    "description": "image, video, audio, application.",
                },
                "mime_type": {"type": "string", "description": "e.g. image/png."},
                "parent": {
                    "type": "integer",
                    "description": "Only media attached to this post.",
                },
                **_PAGING,
            }
        ),
    ),
    Tool(
        name="wordpress_upload_media",
        description=(
            "Upload a file of this run to the media library, then set its title, alt text and "
            "caption. Returns the media item with its id and source_url."
        ),
        input_schema=_schema(
            {
                "file": {
                    "type": "string",
                    "description": "A run file's id.",
                    "x-oc8-file": True,
                },
                "title": {"type": "string"},
                "alt_text": {"type": "string"},
                "caption": {"type": "string"},
            },
            ["file"],
        ),
    ),
    Tool(
        name="wordpress_update_media",
        description="Change a media item's title, alt text, caption or description.",
        input_schema=_schema(
            {
                "id": _MEDIA_ID,
                "title": {"type": "string"},
                "alt_text": {"type": "string"},
                "caption": {"type": "string"},
                "description": {"type": "string"},
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_delete_media",
        description=(
            "Delete a media item permanently. WordPress media has no trash, so this always uses "
            "force=true and cannot be undone; posts that use the file lose it."
        ),
        input_schema=_schema({"id": _MEDIA_ID}, ["id"]),
    ),
    Tool(
        name="wordpress_list_comments",
        description="List comments, one page at a time, optionally for one post or one status.",
        input_schema=_schema(
            {
                "post": {
                    "type": "integer",
                    "description": "Only comments on this post id.",
                },
                "status": {"type": "string", "enum": list(_COMMENT_STATUSES)},
                "search": {"type": "string"},
                **_PAGING,
            }
        ),
    ),
    Tool(
        name="wordpress_moderate_comment",
        description=(
            "Approve a comment (it becomes public), hold it for review, or mark it spam or trash."
        ),
        input_schema=_schema(
            {"id": _COMMENT_ID, "action": {"type": "string", "enum": list(_ACTIONS)}},
            ["id", "action"],
        ),
    ),
    Tool(
        name="wordpress_reply_comment",
        description=(
            "Reply to a comment as the site user. The reply is public once approved and is "
            "posted under the same post."
        ),
        input_schema=_schema({"id": _COMMENT_ID, "content": {"type": "string"}}, ["id", "content"]),
    ),
    Tool(
        name="wordpress_delete_comment",
        description=(
            "Move a comment to the trash (recoverable). With force=true it is deleted "
            "permanently and cannot be recovered."
        ),
        input_schema=_schema(
            {
                "id": _COMMENT_ID,
                "force": {
                    "type": "boolean",
                    "description": "Delete permanently (default false).",
                },
            },
            ["id"],
        ),
    ),
    Tool(
        name="wordpress_list_terms",
        description="List the terms of a taxonomy (categories by default), one page at a time.",
        input_schema=_schema({"taxonomy": _TAXONOMY_PROP, "search": {"type": "string"}, **_PAGING}),
    ),
    Tool(
        name="wordpress_create_term",
        description="Create a term (a category, tag or custom taxonomy term).",
        input_schema=_schema({"taxonomy": _TAXONOMY_PROP, **_TERM_PROPS}, ["name"]),
    ),
    Tool(
        name="wordpress_update_term",
        description="Change a term's name, slug, description or parent.",
        input_schema=_schema({"taxonomy": _TAXONOMY_PROP, "id": _TERM_ID, **_TERM_PROPS}, ["id"]),
    ),
    Tool(
        name="wordpress_delete_term",
        description=(
            "Delete a term permanently. WordPress requires force=true for terms, so this cannot "
            "be undone; posts lose the term."
        ),
        input_schema=_schema({"taxonomy": _TAXONOMY_PROP, "id": _TERM_ID}, ["id"]),
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "wordpress_list_media": wordpress_list_media,
    "wordpress_upload_media": wordpress_upload_media,
    "wordpress_update_media": wordpress_update_media,
    "wordpress_delete_media": wordpress_delete_media,
    "wordpress_list_comments": wordpress_list_comments,
    "wordpress_moderate_comment": wordpress_moderate_comment,
    "wordpress_reply_comment": wordpress_reply_comment,
    "wordpress_delete_comment": wordpress_delete_comment,
    "wordpress_list_terms": wordpress_list_terms,
    "wordpress_create_term": wordpress_create_term,
    "wordpress_update_term": wordpress_update_term,
    "wordpress_delete_term": wordpress_delete_term,
}
