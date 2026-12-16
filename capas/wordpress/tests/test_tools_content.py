from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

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

from collections.abc import Callable  # noqa: E402

from mcp_bridge import client  # noqa: E402
from mcp_bridge.tools import content, site  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()


def _post(post_id: int, status: str = "draft", **extra: Any) -> dict[str, Any]:
    return {
        "id": post_id,
        "type": "post",
        "status": status,
        "title": {"raw": f"Post {post_id}", "rendered": f"Post {post_id}"},
        "content": {"raw": "x" * 6000},
        "excerpt": {"raw": ""},
        "_links": {"self": []},
        **extra,
    }


@pytest.mark.asyncio
async def test_list_posts_is_one_shaped_page(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on(
        "GET",
        "/wp/v2/posts",
        client.Page(data=[_post(i) for i in range(20)], total=100, total_pages=5),
    )
    result = await content.wordpress_list_posts({})
    assert fake.call("GET", "/wp/v2/posts")["params"]["per_page"] == 20
    assert len(result["items"]) == 20
    assert result["total"] == 100 and result["total_pages"] == 5
    assert "_links" not in str(result)
    assert "cut" in result["items"][0]["content"]
    assert len(str(result)) < 120_000
    await content.wordpress_list_posts({"per_page": 500})
    assert fake.calls[-1][2]["params"]["per_page"] == 100


@pytest.mark.asyncio
async def test_create_post_refuses_publish(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_publish_post"):
        await content.wordpress_create_post({"title": "t", "status": "publish"})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_create_post_defaults_to_draft_and_future_needs_a_date(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/pages", _post(7))
    await content.wordpress_create_post({"post_type": "pages", "title": "t"})
    assert fake.call("POST", "/wp/v2/pages")["json"] == {"title": "t", "status": "draft"}
    with pytest.raises(client.WordPressError, match="date"):
        await content.wordpress_create_post({"title": "t", "status": "future"})


@pytest.mark.asyncio
async def test_update_post_refuses_a_published_target(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "publish"))
    with pytest.raises(client.WordPressError, match="wordpress_update_published_post"):
        await content.wordpress_update_post({"id": 5, "title": "new"})
    assert fake.call("GET", "/wp/v2/posts/5")["params"] == {"context": "edit"}
    assert [m for m, _, _ in fake.calls] == ["GET"]


@pytest.mark.asyncio
async def test_update_post_writes_a_draft(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "draft"))
    fake.on("POST", "/wp/v2/posts/5", _post(5, "draft"))
    await content.wordpress_update_post({"id": 5, "title": "new"})
    assert fake.call("POST", "/wp/v2/posts/5")["json"] == {"title": "new"}


@pytest.mark.asyncio
async def test_update_published_post_refuses_a_draft(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "draft"))
    with pytest.raises(client.WordPressError, match="wordpress_update_post"):
        await content.wordpress_update_published_post({"id": 5, "title": "new"})
    assert [m for m, _, _ in fake.calls] == ["GET"]


@pytest.mark.asyncio
async def test_update_published_post_writes_a_live_post(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "publish"))
    fake.on("POST", "/wp/v2/posts/5", _post(5, "publish"))
    await content.wordpress_update_published_post({"id": 5, "title": "new"})
    assert fake.call("POST", "/wp/v2/posts/5")["json"] == {"title": "new"}


@pytest.mark.asyncio
async def test_publish_post_sets_status(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/posts/5", _post(5, "publish"))
    await content.wordpress_publish_post({"id": 5})
    assert fake.call("POST", "/wp/v2/posts/5")["json"] == {"status": "publish"}
    await content.wordpress_publish_post({"id": 5, "date": "2999-01-01T09:00:00"})
    assert fake.calls[-1][2]["json"] == {"status": "future", "date": "2999-01-01T09:00:00"}
    with pytest.raises(client.WordPressError, match="ISO"):
        await content.wordpress_publish_post({"id": 5, "date": "soon"})


@pytest.mark.asyncio
async def test_delete_post_goes_to_trash_by_default(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("DELETE", "/wp/v2/posts/5", {"deleted": False, "previous": _post(5)})
    result = await content.wordpress_delete_post({"id": 5})
    assert fake.call("DELETE", "/wp/v2/posts/5")["params"]["force"] == "false"
    assert result["trashed"] is True
    await content.wordpress_delete_post({"id": 5, "force": True})
    assert fake.calls[-1][2]["params"]["force"] == "true"


@pytest.mark.asyncio
async def test_site_info_lists_namespaces_and_types(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on(
        "GET",
        "/",
        {
            "name": "Blog",
            "url": "https://b.example",
            "description": "d",
            "namespaces": ["wp/v2", "wc/v3"],
        },
    )
    fake.on("GET", "/wp/v2/users/me", {"id": 1, "name": "Ana", "roles": ["editor"]})
    fake.on("GET", "/wp/v2/types", {"post": {"rest_base": "posts"}, "page": {"rest_base": "pages"}})
    fake.on("GET", "/wp/v2/taxonomies", {"category": {"rest_base": "categories"}})
    info = await site.wordpress_site_info({})
    assert info["current_user"] == {"id": 1, "name": "Ana", "roles": ["editor"]}
    assert "wc/v3" in info["namespaces"]
    assert info["post_types"] == {"post": "posts", "page": "pages"}
    assert info["taxonomies"] == {"category": "categories"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["../users", "Posts", "a/b", ""])
async def test_bad_post_type_is_refused(fake_wordpress: Callable[[Any], Any], bad: str) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="post_type"):
        await content.wordpress_get_post({"post_type": bad, "id": 1})
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["wordpress_create_post", "wordpress_update_post"])
async def test_write_tools_refuse_future_and_publish(
    fake_wordpress: Callable[[Any], Any], tool: str
) -> None:
    fake = fake_wordpress(client)
    handler = content.CALL_HANDLERS[tool]
    with pytest.raises(client.WordPressError, match="wordpress_publish_post"):
        await handler({"id": 5, "title": "t", "status": "future", "date": "2001-01-01T00:00:00"})
    with pytest.raises(client.WordPressError, match="wordpress_publish_post"):
        await handler({"id": 5, "title": "t", "status": "publish"})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_update_published_post_refuses_bad_statuses(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    for status in ("publish", "future", "trash"):
        with pytest.raises(client.WordPressError):
            await content.wordpress_update_published_post({"id": 5, "status": status})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_update_post_refuses_a_scheduled_target(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "future"))
    with pytest.raises(client.WordPressError, match="wordpress_update_published_post"):
        await content.wordpress_update_post({"id": 5, "date": "2001-01-01T00:00:00"})
    assert [m for m, _, _ in fake.calls] == ["GET"]


@pytest.mark.asyncio
async def test_update_published_post_accepts_a_scheduled_target(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "future"))
    fake.on("POST", "/wp/v2/posts/5", _post(5, "future"))
    await content.wordpress_update_published_post({"id": 5, "title": "new"})
    assert fake.call("POST", "/wp/v2/posts/5")["json"] == {"title": "new"}


@pytest.mark.asyncio
async def test_update_published_post_can_unpublish(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts/5", _post(5, "publish"))
    fake.on("POST", "/wp/v2/posts/5", _post(5, "draft"))
    await content.wordpress_update_published_post({"id": 5, "status": "draft"})
    assert fake.call("POST", "/wp/v2/posts/5")["json"] == {"status": "draft"}


@pytest.mark.asyncio
async def test_publish_post_naive_near_date_is_not_called_future(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/posts/5", _post(5, "publish"))
    await content.wordpress_publish_post({"id": 5, "date": "2001-01-01T09:00:00"})
    assert fake.calls[-1][2]["json"] == {"status": "publish", "date": "2001-01-01T09:00:00"}


_TYPES = {
    "post": {"rest_base": "posts"},
    "page": {"rest_base": "pages"},
    "attachment": {"rest_base": "media"},
    "wp_template": {"rest_base": "templates"},
    "wp_block": {"rest_base": "blocks"},
    "product": {"rest_base": "products"},
}


@pytest.fixture(autouse=True)
def _primed_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content, "_content_bases", frozenset({"posts", "pages"}))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["users", "media", "templates", "settings"])
async def test_post_type_must_be_a_content_type(
    fake_wordpress: Callable[[Any], Any], monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setattr(content, "_content_bases", None)
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/types", _TYPES)
    with pytest.raises(client.WordPressError, match="products"):
        await content.wordpress_delete_post({"post_type": bad, "id": 3, "force": True})
    assert [m for m, _, _ in fake.calls] == ["GET"]


@pytest.mark.asyncio
async def test_custom_type_is_allowed_and_types_are_fetched_once(
    fake_wordpress: Callable[[Any], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content, "_content_bases", None)
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/types", _TYPES)
    fake.on("GET", "/wp/v2/products/4", _post(4))
    await content.wordpress_get_post({"post_type": "products", "id": 4})
    await content.wordpress_get_post({"post_type": "products", "id": 4})
    assert [p for _, p, _ in fake.calls].count("/wp/v2/types") == 1


@pytest.mark.asyncio
async def test_menu_items_are_not_a_content_type(
    fake_wordpress: Callable[[Any], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """nav_menu_item is a post type with a REST route; its tools are the menu tools."""
    monkeypatch.setattr(content, "_content_bases", None)
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/types", {**_TYPES, "nav_menu_item": {"rest_base": "menu-items"}})
    with pytest.raises(client.WordPressError) as caught:
        await content.wordpress_get_post({"post_type": "menu-items", "id": 4})
    assert caught.value.code == "bad_post_type"
