"""Trims WordPress answers to what a task needs before they reach a model.

REST answers carry hypermedia links, embedded objects, avatar URL sets and
SEO head markup that cost tokens and say nothing an agent acts on. Long
bodies are cut with a marker that says how much is left and how to get it.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from typing import Any

MAX_BODY = 4000
_DROPPED = frozenset({"_links", "_embedded", "avatar_urls", "yoast_head", "yoast_head_json"})
_TAGS = re.compile(r"<[^>]+>")
_POST_FIELDS = (
    "id",
    "type",
    "status",
    "title",
    "slug",
    "link",
    "date",
    "modified",
    "author",
    "excerpt",
    "content",
    "categories",
    "tags",
    "parent",
    "featured_media",
)


def slim(obj: Any) -> Any:
    """Drop links, embeds, avatar URLs and SEO head markup, at any depth."""
    if isinstance(obj, Mapping):
        return {key: slim(value) for key, value in obj.items() if key not in _DROPPED}
    if isinstance(obj, list | tuple):
        return [slim(item) for item in obj]
    return obj


def _pick(content: Mapping[str, Any] | str | None) -> str | None:
    if content is None or isinstance(content, str):
        return content
    for key in ("raw", "rendered"):
        value = content.get(key)
        if isinstance(value, str):
            return value
    return None


def body(
    content: Mapping[str, Any] | str | None, *, full: bool = False, limit: int = MAX_BODY
) -> str | None:
    """The body text (`raw` over `rendered`), cut at `limit` unless `full`."""
    text = _pick(content)
    if text is None or full or len(text) <= limit:
        return text
    rest = len(text) - limit
    return f"{text[:limit]}… [cut, {rest} more characters; ask with full=true]"


def text(content: Mapping[str, Any] | str | None) -> str:
    """A title or excerpt as plain text: tags stripped, entities decoded."""
    picked = _pick(content)
    if not picked:
        return ""
    return html.unescape(_TAGS.sub("", picked)).strip()


def post(obj: Mapping[str, Any], *, full: bool = False) -> dict[str, Any]:
    """The fields of a post or page an agent works with."""
    shaped = {field: obj.get(field) for field in _POST_FIELDS}
    shaped["title"] = text(obj.get("title"))
    shaped["excerpt"] = text(obj.get("excerpt"))
    shaped["content"] = body(obj.get("content"), full=full)
    return shaped
