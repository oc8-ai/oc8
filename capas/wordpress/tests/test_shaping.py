from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Drop every cached `connector`/`mcp_bridge` module: both names are shared
    by every capa, and sys.modules is keyed by name, not path."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge"} or n.startswith(("connector.", "mcp_bridge."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge import shaping  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()


def test_body_prefers_raw_and_cuts() -> None:
    raw = "a" * 5000
    content = {"raw": raw, "rendered": "<p>rendered</p>"}
    assert shaping.body(content) == "a" * 4000 + (
        "… [cut, 1000 more characters; ask with full=true]"
    )
    assert shaping.body(content, full=True) == raw


def test_body_falls_back_to_rendered_and_accepts_plain_text() -> None:
    assert shaping.body({"rendered": "<p>Hi</p>"}) == "<p>Hi</p>"
    assert shaping.body("short") == "short"
    assert shaping.body(None) is None
    assert shaping.body("abcdef", limit=3) == "abc… [cut, 3 more characters; ask with full=true]"


def test_slim_drops_links() -> None:
    obj = {
        "id": 1,
        "_links": {"self": []},
        "_embedded": {"author": []},
        "yoast_head": "<meta>",
        "author": {"id": 2, "avatar_urls": {"24": "x"}},
        "items": [{"id": 3, "_links": {}}],
    }
    assert shaping.slim(obj) == {"id": 1, "author": {"id": 2}, "items": [{"id": 3}]}


def test_post_flattens_title_and_excerpt() -> None:
    raw = {
        "id": 7,
        "type": "post",
        "status": "draft",
        "title": {"rendered": "Hello &amp; <em>World</em>"},
        "slug": "hello",
        "link": "https://blog.example.org/?p=7",
        "date": "2026-12-01T10:00:00",
        "modified": "2026-12-02T10:00:00",
        "author": 2,
        "excerpt": {"rendered": "<p>Short &#8220;intro&#8221;</p>\n", "protected": False},
        "content": {"raw": "<!-- wp:paragraph -->Body", "rendered": "<p>Body</p>"},
        "categories": [1],
        "tags": [4, 5],
        "featured_media": 0,
        "guid": {"rendered": "x"},
        "_links": {},
        "meta": {"footnotes": ""},
    }
    shaped = shaping.post(raw)
    assert shaped == {
        "id": 7,
        "type": "post",
        "status": "draft",
        "title": "Hello & World",
        "slug": "hello",
        "link": "https://blog.example.org/?p=7",
        "date": "2026-12-01T10:00:00",
        "modified": "2026-12-02T10:00:00",
        "author": 2,
        "excerpt": "Short “intro”",
        "content": "<!-- wp:paragraph -->Body",
        "categories": [1],
        "tags": [4, 5],
        "parent": None,
        "featured_media": 0,
    }


def test_post_prefers_raw_title() -> None:
    assert shaping.post({"title": {"raw": "Raw <b>t</b>", "rendered": "x"}})["title"] == "Raw t"
