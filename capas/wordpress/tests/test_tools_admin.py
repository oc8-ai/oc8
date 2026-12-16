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
from mcp_bridge.tools import admin  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()


def _no_route(_kwargs: dict[str, Any]) -> Any:
    raise client.WordPressError(
        "HTTP 404, rest_no_route: No route was found.", code="rest_no_route", status=404
    )


# --- users ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_user_never_echoes_a_password(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on(
        "POST",
        "/wp/v2/users",
        lambda kw: {
            "id": 7,
            "username": "ann",
            "email": "ann@example.com",
            "roles": ["editor"],
            "password": kw["json"]["password"],
        },
    )
    result = await admin.wordpress_create_user(
        {"username": "ann", "email": "ann@example.com", "roles": ["editor"]}
    )
    sent = fake.call("POST", "/wp/v2/users")["json"]
    assert len(sent["password"]) >= 24
    assert sent["password"] not in repr(result)
    assert "password" not in repr(result).lower()
    assert result["id"] == 7


@pytest.mark.asyncio
async def test_create_user_refuses_a_password(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="Lost your password"):
        await admin.wordpress_create_user(
            {"username": "ann", "email": "a@example.com", "password": "S3cret-given"}
        )
    assert fake.calls == []
    schema = next(t for t in admin.TOOLS if t.name == "wordpress_create_user").input_schema
    assert "password" not in schema["properties"]


@pytest.mark.asyncio
async def test_create_user_needs_username_and_email(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="username"):
        await admin.wordpress_create_user({"email": "a@example.com"})
    with pytest.raises(client.WordPressError, match="email"):
        await admin.wordpress_create_user({"username": "ann"})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_update_user_refuses_a_password(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="password"):
        await admin.wordpress_update_user({"id": 3, "password": "x"})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_update_user_changes_roles(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/users/3", {"id": 3, "roles": ["author"]})
    result = await admin.wordpress_update_user({"id": 3, "roles": ["author"]})
    assert fake.call("POST", "/wp/v2/users/3")["json"] == {"roles": ["author"]}
    assert result["roles"] == ["author"]


@pytest.mark.asyncio
async def test_list_users_pages(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on(
        "GET",
        "/wp/v2/users",
        client.Page(
            data=[{"id": 1, "username": "a", "email": "a@x", "roles": ["administrator"]}],
            total=1,
            total_pages=1,
        ),
    )
    result = await admin.wordpress_list_users({"role": "administrator", "per_page": 500})
    params = fake.call("GET", "/wp/v2/users")["params"]
    assert params["per_page"] == 100 and params["roles"] == "administrator"
    assert result["items"][0]["id"] == 1


@pytest.mark.asyncio
async def test_delete_user_requires_reassign(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="reassign"):
        await admin.wordpress_delete_user({"id": 3})
    assert fake.calls == []
    fake.on("DELETE", "/wp/v2/users/3", {"deleted": True, "previous": {"id": 3}})
    result = await admin.wordpress_delete_user({"id": 3, "reassign": 1})
    assert fake.call("DELETE", "/wp/v2/users/3")["params"] == {"force": "true", "reassign": 1}
    assert result["deleted"] is True


# --- plugins --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plugin_id_keeps_its_slash(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/plugins/akismet/akismet", {"plugin": "akismet/akismet"})
    await admin.wordpress_activate_plugin({"plugin": "akismet/akismet"})
    assert fake.call("POST", "/wp/v2/plugins/akismet/akismet")["json"] == {"status": "active"}
    fake.on("POST", "/wp/v2/plugins/akismet/akismet", {"plugin": "akismet/akismet"})
    await admin.wordpress_deactivate_plugin({"plugin": "akismet/akismet"})
    fake.on("DELETE", "/wp/v2/plugins/akismet/akismet", {"deleted": True})
    await admin.wordpress_delete_plugin({"plugin": "akismet/akismet"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plugin", ["", "..", "../x", "a/..", "a//b", "/a", "a/", "a b/c", "a/b/c", "a%2Fb", "a?b", 7]
)
async def test_plugin_id_is_validated(fake_wordpress: Callable[[Any], Any], plugin: Any) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="plugin"):
        await admin.wordpress_activate_plugin({"plugin": plugin})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_install_plugin(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/plugins", {"plugin": "akismet/akismet", "status": "inactive"})
    await admin.wordpress_install_plugin({"slug": "akismet"})
    assert fake.call("POST", "/wp/v2/plugins")["json"] == {"slug": "akismet", "status": "inactive"}
    schema = next(t for t in admin.TOOLS if t.name == "wordpress_install_plugin").input_schema
    assert "activate" not in schema["properties"]
    with pytest.raises(client.WordPressError, match="wordpress_activate_plugin"):
        await admin.wordpress_install_plugin({"slug": "akismet", "activate": True})
    assert len(fake.calls) == 1
    with pytest.raises(client.WordPressError, match="slug"):
        await admin.wordpress_install_plugin({"slug": "../evil"})


@pytest.mark.asyncio
async def test_list_plugins(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on(
        "GET",
        "/wp/v2/plugins",
        [{"plugin": "akismet/akismet", "status": "active", "name": "Akismet", "_links": {}}],
    )
    result = await admin.wordpress_list_plugins({})
    assert result["items"][0]["plugin"] == "akismet/akismet"
    assert "_links" not in result["items"][0]


# --- themes ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activate_theme_posts_active(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/themes/twentytwentyfour", {"stylesheet": "twentytwentyfour"})
    await admin.wordpress_activate_theme({"stylesheet": "twentytwentyfour"})
    assert fake.call("POST", "/wp/v2/themes/twentytwentyfour")["json"] == {"status": "active"}


@pytest.mark.asyncio
async def test_activate_theme_no_route_is_readable(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/themes/twentytwentyfour", _no_route)
    with pytest.raises(client.WordPressError, match="cannot activate themes"):
        await admin.wordpress_activate_theme({"stylesheet": "twentytwentyfour"})


@pytest.mark.asyncio
@pytest.mark.parametrize("stylesheet", ["", "a/b", "..", "a b", "a?b", None])
async def test_theme_stylesheet_is_validated(
    fake_wordpress: Callable[[Any], Any], stylesheet: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="stylesheet"):
        await admin.wordpress_activate_theme({"stylesheet": stylesheet})
    assert fake.calls == []


# --- menus ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_menus_404_reads_as_version_hint(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/menus", _no_route)
    with pytest.raises(client.WordPressError, match=r"menus need WordPress 5\.9 or newer"):
        await admin.wordpress_list_menus({})


@pytest.mark.asyncio
async def test_list_menus_with_items(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/menus", [{"id": 4, "name": "Main", "slug": "main"}])
    fake.on(
        "GET",
        "/wp/v2/menu-items",
        [{"id": 11, "title": {"raw": "Home"}, "url": "https://x/", "menu_order": 1}],
    )
    result = await admin.wordpress_list_menus({})
    assert fake.call("GET", "/wp/v2/menu-items")["params"]["menus"] == 4
    assert result["menus"][0]["items"][0]["id"] == 11
    assert result["menus"][0]["name"] == "Main"


@pytest.mark.asyncio
async def test_update_menu_item(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/menu-items/11", {"id": 11})
    await admin.wordpress_update_menu_item({"id": 11, "title": "Start", "menu_order": 2})
    assert fake.call("POST", "/wp/v2/menu-items/11")["json"] == {"title": "Start", "menu_order": 2}
    with pytest.raises(client.WordPressError, match="Nothing to update"):
        await admin.wordpress_update_menu_item({"id": 11})


# --- settings -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_settings_posts_the_dict(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wp/v2/settings", {"title": "New", "description": "d"})
    await admin.wordpress_update_settings({"settings": {"title": "New", "description": "d"}})
    assert fake.call("POST", "/wp/v2/settings")["json"] == {"title": "New", "description": "d"}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["rest_route", "_method", "REST_ROUTE", " _method", "rest.route"])
async def test_update_settings_refuses_route_steering_keys(
    fake_wordpress: Callable[[Any], Any], key: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError):
        await admin.wordpress_update_settings({"settings": {key: "x"}})
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{}, [], "title", None])
async def test_update_settings_needs_a_dict(
    fake_wordpress: Callable[[Any], Any], settings: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="settings"):
        await admin.wordpress_update_settings({"settings": settings})
    assert fake.calls == []


@pytest.mark.asyncio
async def test_get_settings(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/settings", {"title": "T", "url": "https://x"})
    assert (await admin.wordpress_get_settings({}))["title"] == "T"


def test_every_tool_has_a_handler() -> None:
    assert {t.name for t in admin.TOOLS} == set(admin.CALL_HANDLERS)
    assert all(name.startswith("wordpress_") for name in admin.CALL_HANDLERS)


@pytest.mark.asyncio
async def test_list_menus_marks_a_truncated_list(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/menus", [{"id": 4, "name": "Main", "slug": "main"}])
    fake.on(
        "GET",
        "/wp/v2/menu-items",
        client.Page(data=[{"id": i} for i in range(100)], total=130, total_pages=2),
    )
    result = await admin.wordpress_list_menus({})
    assert result["truncated"] is True and result["menus"][0]["truncated"] is True
    fake.on("GET", "/wp/v2/menu-items", [{"id": 1}])
    assert "truncated" not in await admin.wordpress_list_menus({})
