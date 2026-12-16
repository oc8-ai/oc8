from __future__ import annotations

import base64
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
from mcp_bridge.tools import media  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

_TAXONOMIES = {
    "category": {"rest_base": "categories"},
    "post_tag": {"rest_base": "tags"},
    "genre": {"rest_base": "genres"},
}


def _file(name: str = "a/b/pic.png", mime: str = "image/png") -> dict[str, Any]:
    return {
        "name": name,
        "mime_type": mime,
        "content_base64": base64.b64encode(b"PNGDATA").decode(),
    }


@pytest.fixture(autouse=True)
def _primed_taxonomies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media, "_term_bases", frozenset({"categories", "tags", "genres"}))


@pytest.mark.asyncio
async def test_upload_media_sends_bytes_with_filename(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/media", {"id": 9, "source_url": "https://x/pic.png"})
    fake.on("POST", "/wp/v2/media/9", {"id": 9, "alt_text": "alt", "title": {"raw": "T"}})
    await media.wordpress_upload_media(
        {
            "file": _file('we"ird\r\n/pic.png'),
            "title": "T",
            "alt_text": "alt",
            "caption": "c",
        }
    )
    upload = fake.call("POST", "/wp/v2/media")
    assert upload["content"] == b"PNGDATA"
    assert upload["headers"] == {
        "Content-Type": "image/png",
        "Content-Disposition": 'attachment; filename="pic.png"',
    }
    assert fake.call("POST", "/wp/v2/media/9")["json"] == {
        "title": "T",
        "alt_text": "alt",
        "caption": "c",
    }


@pytest.mark.asyncio
async def test_upload_media_without_metadata_makes_one_call(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/media", {"id": 9})
    await media.wordpress_upload_media({"file": _file()})
    assert len(fake.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, "12", {}, {"name": "x"}, {"content_base64": "!!"}])
async def test_upload_media_rejects_a_missing_file(
    fake_wordpress: Callable[[Any], Any], bad: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="file"):
        await media.wordpress_upload_media({"file": bad})
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", ["multipart/form-data", "application/x-www-form-urlencoded"])
async def test_upload_media_refuses_form_mime_types(
    fake_wordpress: Callable[[Any], Any], mime: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="mime"):
        await media.wordpress_upload_media({"file": _file(mime=mime)})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_delete_media_always_forces(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("DELETE", "/wp/v2/media/4", {"deleted": True, "previous": {"id": 4}})
    await media.wordpress_delete_media({"id": 4, "force": False})
    assert fake.call("DELETE", "/wp/v2/media/4")["params"] == {"force": "true"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "status"),
    [("approve", "approved"), ("hold", "hold"), ("spam", "spam"), ("trash", "trash")],
)
async def test_moderate_comment_maps_actions(
    fake_wordpress: Callable[[Any], Any], action: str, status: str
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/comments/3", {"id": 3, "status": status})
    await media.wordpress_moderate_comment({"id": 3, "action": action})
    assert fake.call("POST", "/wp/v2/comments/3")["json"] == {"status": status}


@pytest.mark.asyncio
async def test_moderate_comment_refuses_an_unknown_action(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="approve"):
        await media.wordpress_moderate_comment({"id": 3, "action": "delete"})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_reply_comment_sets_parent_and_post(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/comments/3", {"id": 3, "post": 42})
    fake.on("POST", "/wp/v2/comments", {"id": 8, "post": 42, "parent": 3})
    await media.wordpress_reply_comment({"id": 3, "content": "thanks"})
    assert fake.call("POST", "/wp/v2/comments")["json"] == {
        "post": 42,
        "parent": 3,
        "content": "thanks",
    }


@pytest.mark.asyncio
async def test_delete_comment_trashes_unless_forced(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("DELETE", "/wp/v2/comments/3", {"id": 3})
    await media.wordpress_delete_comment({"id": 3})
    assert fake.call("DELETE", "/wp/v2/comments/3")["params"] == {"force": "false"}


@pytest.mark.asyncio
async def test_list_comments_passes_filters(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/comments", client.Page(data=[{"id": 1}], total=1, total_pages=1))
    result = await media.wordpress_list_comments({"post": 5, "status": "hold", "per_page": 500})
    params = fake.call("GET", "/wp/v2/comments")["params"]
    assert params["post"] == 5 and params["status"] == "hold" and params["per_page"] == 100
    assert result["total"] == 1


@pytest.mark.asyncio
async def test_delete_term_forces(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("DELETE", "/wp/v2/categories/6", {"deleted": True, "previous": {"id": 6}})
    await media.wordpress_delete_term({"taxonomy": "categories", "id": 6})
    assert fake.call("DELETE", "/wp/v2/categories/6")["params"] == {"force": "true"}


@pytest.mark.asyncio
async def test_create_and_update_term(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/genres", {"id": 1})
    fake.on("POST", "/wp/v2/genres/1", {"id": 1})
    await media.wordpress_create_term({"taxonomy": "genres", "name": "Jazz", "parent": 2})
    assert fake.call("POST", "/wp/v2/genres")["json"] == {"name": "Jazz", "parent": 2}
    await media.wordpress_update_term({"taxonomy": "genres", "id": 1, "description": "d"})
    assert fake.call("POST", "/wp/v2/genres/1")["json"] == {"description": "d"}


@pytest.mark.asyncio
async def test_list_terms_defaults_to_categories(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/categories", client.Page(data=[], total=0, total_pages=1))
    await media.wordpress_list_terms({})
    fake.on("GET", "/wp/v2/genres", client.Page(data=[], total=0, total_pages=1))
    await media.wordpress_list_terms({"taxonomy": "genres"})


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["users", "settings", "../x", "Categories", 5])
async def test_invalid_taxonomy_refused(fake_wordpress: Callable[[Any], Any], bad: Any) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="categories"):
        await media.wordpress_list_terms({"taxonomy": bad})
    with pytest.raises(client.WordPressError):
        await media.wordpress_delete_term({"taxonomy": bad, "id": 1})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_taxonomies_are_fetched_once(
    fake_wordpress: Callable[[Any], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(media, "_term_bases", None)
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/taxonomies", _TAXONOMIES)
    fake.on("GET", "/wp/v2/categories", client.Page(data=[], total=0, total_pages=1))
    fake.on("GET", "/wp/v2/genres", client.Page(data=[], total=0, total_pages=1))
    await media.wordpress_list_terms({})
    await media.wordpress_list_terms({"taxonomy": "genres"})
    assert [p for _, p, _ in fake.calls].count("/wp/v2/taxonomies") == 1
    with pytest.raises(client.WordPressError, match="genres"):
        await media.wordpress_list_terms({"taxonomy": "users"})


@pytest.mark.asyncio
async def test_list_comments_uses_view_context(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/comments", client.Page(data=[], total=0, total_pages=1))
    await media.wordpress_list_comments({})
    assert fake.call("GET", "/wp/v2/comments")["params"]["context"] == "view"


@pytest.mark.asyncio
async def test_upload_media_strips_control_characters_from_mime(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/media", {"id": 9})
    await media.wordpress_upload_media({"file": _file(mime="image/png\r\nX-Evil: 1\x00")})
    content_type = fake.call("POST", "/wp/v2/media")["headers"]["Content-Type"]
    assert content_type == "image/pngX-Evil: 1"


@pytest.mark.asyncio
async def test_upload_media_refuses_a_mime_that_is_empty_after_cleaning(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="mime"):
        await media.wordpress_upload_media({"file": _file(mime="\r\n\x00")})


@pytest.mark.asyncio
async def test_upload_media_followup_failure_names_the_new_media_id(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/media", {"id": 9})

    def boom(_kwargs: dict[str, Any]) -> Any:
        raise client.WordPressError("HTTP 500", status=500)

    fake.on("POST", "/wp/v2/media/9", boom)
    with pytest.raises(client.WordPressError, match=r"media id 9.*wordpress_update_media"):
        await media.wordpress_upload_media({"file": _file(), "title": "T"})
