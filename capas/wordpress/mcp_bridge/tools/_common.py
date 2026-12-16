"""Helpers shared by the tool modules."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .. import client

_DEFAULT_PER_PAGE = 20
_MAX_PER_PAGE = 100

_PAGING = {
    "page": {"type": "integer", "description": "Page number, from 1."},
    "per_page": {"type": "integer", "description": "Items per page (default 20, max 100)."},
}


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _record_id(args: Mapping[str, Any]) -> int:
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


def _listing(page: client.Page, shape: Callable[[Any], Any]) -> dict[str, Any]:
    items = page.data if isinstance(page.data, list) else []
    return {
        "items": [shape(item) for item in items],
        "total": page.total if page.total is not None else len(items),
        "total_pages": page.total_pages if page.total_pages is not None else 1,
    }


def _record(value: Any) -> dict[str, Any]:
    """One shaped record as a tool result: WordPress answers a single-record
    route with an object; anything else is passed on under `result`."""
    if isinstance(value, Mapping):
        return dict(value)
    return {"result": value}
