from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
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

from mcp_bridge import __main__ as bridge  # noqa: E402
from mcp_bridge import client  # noqa: E402
from mcp_bridge.tools import generic  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

SITE = "https://blog.example.org"
PASSWORD = "abcd efgh"

_ESCAPES = [
    "https://evil.example/x",
    "//evil.example/x",
    "/../wp/v2/users",
    "/wp/v2/..\\..\\x",
    "\\evil.example\\x",
    "wp/v2/posts",
]

_HANDLERS = {
    "wordpress_api_get": lambda path, **kw: generic.wordpress_api_get({"path": path, **kw}),
    "wordpress_api_write": lambda path, **kw: generic.wordpress_api_write(
        {"path": path, "method": "POST", **kw}
    ),
    "wordpress_api_delete": lambda path, **kw: generic.wordpress_api_delete({"path": path, **kw}),
}


# --- tool level (fake client.request) -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_HANDLERS))
@pytest.mark.parametrize("path", _ESCAPES)
async def test_generic_paths_cannot_leave_the_site(
    fake_wordpress: Callable[[Any], Any], tool: str, path: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool](path)
    assert tool in str(caught.value)
    assert caught.value.code == "bad_path"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "DELETE", "get", "HEAD", "OPTIONS", "", None, 1])
async def test_api_write_rejects_get_and_delete_methods(
    fake_wordpress: Callable[[Any], Any], method: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_api_write") as caught:
        await generic.wordpress_api_write({"path": "/wp/v2/posts/1", "method": method})
    assert caught.value.code == "bad_method"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "patch"])
async def test_api_write_sends_the_body_as_json(
    fake_wordpress: Callable[[Any], Any], method: str
) -> None:
    fake = fake_wordpress(client)
    fake.on(method, "/wc/v3/products/5", {"id": 5, "name": "Mug", "_links": {"self": []}})
    result = await generic.wordpress_api_write(
        {
            "path": "/wc/v3/products/5",
            "method": method,
            "body": {"name": "Mug"},
            "params": {"context": "edit"},
        }
    )
    call = fake.call(method, "/wc/v3/products/5")
    assert call == {"params": {"context": "edit"}, "json": {"name": "Mug"}}
    assert result["data"] == {"id": 5, "name": "Mug"}


@pytest.mark.asyncio
async def test_api_write_sends_an_array_body(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/myplugin/v1/batch", [])
    await generic.wordpress_api_write(
        {"path": "/myplugin/v1/batch", "method": "POST", "body": [{"id": 1}]}
    )
    assert fake.call("POST", "/myplugin/v1/batch")["json"] == [{"id": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["title=x&_method=DELETE", 3, True, b"raw"])
async def test_api_write_refuses_a_non_json_body(
    fake_wordpress: Callable[[Any], Any], body: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_api_write") as caught:
        await generic.wordpress_api_write({"path": "/wp/v2/posts", "method": "POST", "body": body})
    assert caught.value.code == "bad_body"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["_method", "_METHOD", "rest_route", "rest.route", " rest_route"])
async def test_api_write_refuses_route_and_verb_fields_in_the_body(
    fake_wordpress: Callable[[Any], Any], key: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await generic.wordpress_api_write(
            {"path": "/wp/v2/posts/1", "method": "POST", "body": {key: "DELETE"}}
        )
    assert caught.value.code == "forbidden_param"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        "per_page=5",
        ["a"],
        {"filter": {"nested": 1}},
        {"ids": [1, {"x": 2}]},
        {"ids": [[1]]},
    ],
)
async def test_generic_params_must_be_flat(
    fake_wordpress: Callable[[Any], Any], params: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_api_get") as caught:
        await generic.wordpress_api_get({"path": "/wp/v2/posts", "params": params})
    assert caught.value.code == "bad_params"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_HANDLERS))
@pytest.mark.parametrize("key", ["rest_route", "_method", "Rest_Route", "_method[]"])
async def test_generic_params_refuse_route_and_verb_fields(
    fake_wordpress: Callable[[Any], Any], tool: str, key: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool]("/wp/v2/posts/1", params={key: "/wp/v2/users"})
    assert caught.value.code == "forbidden_param"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_HANDLERS))
@pytest.mark.parametrize(
    "path",
    [
        "/wp/v2/users/me/application-passwords",
        "/wp/v2/users/3/application-passwords/abc",
        "/wp/v2/users/me/APPLICATION-PASSWORDS",
        "/%2Fwp/v2/users/me/application-passwords",
        "/wp/v2/users/me/application%2Dpasswords",
        "/wp/v2/plugins/akismet/akismet/files",
        "/x/theme-editor",
    ],
)
async def test_api_get_cannot_reach_application_passwords(
    fake_wordpress: Callable[[Any], Any], tool: str, path: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool](path)
    assert tool in str(caught.value)
    assert caught.value.code in {"blocked_route", "bad_path"}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_generic_results_are_redacted(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    hooks = [
        {
            "id": 1,
            "name": "Order created",
            "delivery_url": "https://hooks.example/x",
            "secret": "whsec-plain",
            "consumer_secret": "cs_plain",
            "_links": {"self": [{"href": "https://blog.example.org/wp-json/wc/v3/webhooks/1"}]},
        }
    ]
    # The fake skips the client's own redaction: the tool must redact by itself.
    fake.on("GET", "/wc/v3/webhooks", client.Page(data=hooks, total=1, total_pages=1))
    result = await generic.wordpress_api_get({"path": "/wc/v3/webhooks"})
    assert "whsec-plain" not in repr(result)
    assert "cs_plain" not in repr(result)
    assert result["data"][0]["secret"] == client.REDACTED
    assert result["data"][0]["consumer_secret"] == client.REDACTED
    assert "_links" not in result["data"][0]
    assert result["total"] == 1
    assert result["total_pages"] == 1


@pytest.mark.asyncio
async def test_api_get_passes_params(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wc/v3/orders", client.Page(data=[{"id": 9}], total=40, total_pages=4))
    result = await generic.wordpress_api_get(
        {
            "path": "/wc/v3/orders",
            "params": {"status": "processing", "per_page": 10, "include": [9, 10], "x": True},
        }
    )
    call = fake.call("GET", "/wc/v3/orders")
    assert call == {
        "params": {"status": "processing", "per_page": 10, "include": [9, 10], "x": True}
    }
    assert result == {"status": None, "data": [{"id": 9}], "total": 40, "total_pages": 4}


@pytest.mark.asyncio
async def test_api_delete_sends_delete_with_params(fake_wordpress: Callable[[Any], Any]) -> None:
    fake = fake_wordpress(client)
    fake.on("DELETE", "/wc/v3/products/5", {"id": 5, "deleted": True})
    await generic.wordpress_api_delete(
        {"path": "/wc/v3/products/5", "params": {"force": True}, "method": "GET"}
    )
    assert fake.calls == [("DELETE", "/wc/v3/products/5", {"params": {"force": True}})]


@pytest.mark.asyncio
async def test_api_get_ignores_a_method_and_never_sends_headers_or_content(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", "/wp/v2/posts", [])
    await generic.wordpress_api_get(
        {
            "path": "/wp/v2/posts",
            "method": "DELETE",
            "headers": {"X-HTTP-Method-Override": "DELETE"},
            "content": "x",
            "body": {"a": 1},
        }
    )
    assert fake.calls == [("GET", "/wp/v2/posts", {"params": None})]


def test_generic_tools_are_served_and_point_at_site_info() -> None:
    names = {t.name for t in generic.TOOLS}
    assert names == {"wordpress_api_get", "wordpress_api_write", "wordpress_api_delete"}
    for tool in generic.TOOLS:
        assert tool in bridge.ALL_TOOLS
        assert bridge.ALL_HANDLERS[tool.name] is generic.CALL_HANDLERS[tool.name]
        assert "wordpress_site_info" in (tool.description or "")
        props = tool.input_schema["properties"]
        assert "headers" not in props and "content" not in props
        assert tool.input_schema["required"][0] == "path"
    write = next(t for t in generic.TOOLS if t.name == "wordpress_api_write")
    assert write.input_schema["properties"]["method"]["enum"] == ["POST", "PUT", "PATCH"]


# --- HTTP level (real client, MockTransport) ------------------------------------


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Run the real client against a MockTransport and record every request."""
    monkeypatch.setenv(client.URL_ENV, SITE)
    monkeypatch.setenv(client.USER_ENV, "ana")
    monkeypatch.setenv(client.PASSWORD_ENV, PASSWORD)
    monkeypatch.setattr(client, "_root", None)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/wp-json/":
            return httpx.Response(200, json={"name": "Blog", "namespaces": ["wp/v2", "wc/v3"]})
        if request.url.path == "/wp-json/wc/v3/webhooks":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "consumer_key": "ck_plain",
                        "consumer_secret": "cs_plain",
                        "config": {"auth": {"secret": "nested_plain"}},
                    }
                ],
                headers={"X-WP-Total": "1", "X-WP-TotalPages": "1"},
            )
        return httpx.Response(201 if request.method == "POST" else 200, json={"ok": True})

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    return seen


_NO_REQUEST_CASES: list[tuple[str, dict[str, Any]]] = [
    ("wordpress_api_get", {"path": "//evil.example/x"}),
    ("wordpress_api_get", {"path": "https://evil.example/x"}),
    ("wordpress_api_get", {"path": "/../wp/v2/users"}),
    ("wordpress_api_get", {"path": "/wp/v2/users/me/application-passwords"}),
    ("wordpress_api_get", {"path": "/%2Fwp/v2/users/me/application-passwords"}),
    ("wordpress_api_get", {"path": "/wp/v2/posts", "params": {"rest_route": "/wp/v2/users"}}),
    ("wordpress_api_delete", {"path": "/wp/v2/posts/1", "params": {"rest_route": "/x"}}),
    (
        "wordpress_api_write",
        {"path": "/wp/v2/posts/1", "method": "POST", "body": {"_method": "DELETE"}},
    ),
    (
        "wordpress_api_write",
        {"path": "//evil.example/x", "method": "PUT", "body": {"a": 1}},
    ),
    (
        "wordpress_api_write",
        {
            "path": "/wp/v2/users/me/application-passwords",
            "method": "POST",
            "body": {"name": "x"},
        },
    ),
    ("wordpress_api_delete", {"path": "https://evil.example/x"}),
    ("wordpress_api_delete", {"path": "/wp/v2/users/1/application-passwords"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), _NO_REQUEST_CASES)
async def test_no_request_leaves_for_unsafe_generic_calls(
    wire: list[httpx.Request], tool: str, args: dict[str, Any]
) -> None:
    with pytest.raises(client.WordPressError):
        await generic.CALL_HANDLERS[tool](args)
    assert wire == []


@pytest.mark.asyncio
async def test_unsafe_generic_call_through_the_bridge_is_an_error_and_sends_nothing(
    wire: list[httpx.Request],
) -> None:
    import mcp.types as types

    result = await bridge._on_call_tool(
        None,  # type: ignore[arg-type]
        types.CallToolRequestParams(
            name="wordpress_api_get", arguments={"path": "//evil.example/x"}
        ),
    )
    assert result.is_error
    assert wire == []


@pytest.mark.asyncio
async def test_woocommerce_keys_come_back_redacted_over_http(wire: list[httpx.Request]) -> None:
    result = await generic.wordpress_api_get({"path": "/wc/v3/webhooks"})
    text = repr(result)
    for secret in ("ck_plain", "cs_plain", "nested_plain"):
        assert secret not in text
    item = result["data"][0]
    assert item["consumer_key"] == client.REDACTED
    assert item["consumer_secret"] == client.REDACTED
    assert item["config"]["auth"]["secret"] == client.REDACTED
    assert result["status"] == 200
    assert (result["total"], result["total_pages"]) == (1, 1)


@pytest.mark.asyncio
async def test_api_write_sends_json_to_the_site_root(wire: list[httpx.Request]) -> None:
    result = await generic.wordpress_api_write(
        {"path": "/wc/v3/products", "method": "POST", "body": {"name": "Mug"}}
    )
    sent = wire[-1]
    assert sent.method == "POST"
    assert str(sent.url) == f"{SITE}/wp-json/wc/v3/products"
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.content) == {"name": "Mug"}
    assert "x-http-method-override" not in sent.headers
    assert result["status"] == 201


# --- gate parity with the dedicated tools ----------------------------------------

_GATED = [
    ("/wp/v2/users", "wordpress_create_user"),
    ("/wp/v2/users/7", "wordpress_update_user"),
    ("/wp/v2/users/me", "wordpress_update_user"),
    ("/WP/V2/Users/7", "wordpress_update_user"),
    ("/wp/v2/users/", "wordpress_create_user"),
    ("/wp/v2/plugins", "wordpress_install_plugin"),
    ("/wp/v2/plugins/akismet/akismet", "wordpress_activate_plugin"),
    ("/wp/v2/%70lugins/akismet/akismet", "wordpress_activate_plugin"),
    ("/wp/v2/themes/twentytwentyfour", "wordpress_activate_theme"),
    ("/wp/v2/settings", "wordpress_update_settings"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["wordpress_api_write", "wordpress_api_delete"])
@pytest.mark.parametrize(("path", "dedicated"), _GATED)
async def test_generic_writes_refuse_routes_with_dedicated_tools(
    fake_wordpress: Callable[[Any], Any], tool: str, path: str, dedicated: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool](path, body={"name": "x"})
    text = str(caught.value)
    assert caught.value.code == "use_dedicated_tool"
    assert tool in text
    assert dedicated in text
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/wp/v2/users2", "/wp/v2/users-extra/1", "/wp/v2/pluginsx", "/wp/v2/settingsx"]
)
async def test_generic_write_gate_matches_at_segment_boundaries(
    fake_wordpress: Callable[[Any], Any], path: str
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", path, {"ok": True})
    fake.on("DELETE", path, {"ok": True})
    await generic.wordpress_api_write({"path": path, "method": "POST", "body": {"a": 1}})
    await generic.wordpress_api_delete({"path": path})
    assert [m for m, _p, _k in fake.calls] == ["POST", "DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/wp/v2/users", "/wp/v2/users/me", "/wp/v2/plugins", "/wp/v2/themes", "/wp/v2/settings"],
)
async def test_api_get_may_read_gated_routes(
    fake_wordpress: Callable[[Any], Any], path: str
) -> None:
    fake = fake_wordpress(client)
    fake.on("GET", path, [])
    await generic.wordpress_api_get({"path": path})
    assert fake.calls[0][:2] == ("GET", path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"email": "a@example.com", "password": "x"},
        {"customer": {"Password": "x"}},
        {"billing": {"meta": [{"key": "a", "user_pass": 1}, {"new_PASSWORD_2": "x"}]}},
        [{"id": 1}, {"password_confirm": "x"}],
        [[{"deep": [{"PASSWORD": None}]}]],
    ],
)
async def test_api_write_refuses_password_keys_at_any_depth(
    fake_wordpress: Callable[[Any], Any], body: Any
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_api_write") as caught:
        await generic.wordpress_api_write(
            {"path": "/wc/v3/customers", "method": "POST", "body": body}
        )
    assert caught.value.code == "password_field"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"user_pass": "x"},
        {"PWD": "x"},
        {"customer": {"pass": "x"}},
        [{"id": 1, "meta": {"User_Pass": "x"}}],
    ],
)
async def test_api_write_refuses_short_password_keys(
    fake_wordpress: Callable[[Any], Any], body: Any
) -> None:
    """WordPress and plugins also call the password `user_pass`, `pass` or `pwd`."""
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError, match="wordpress_api_write") as caught:
        await generic.wordpress_api_write(
            {"path": "/wc/v3/customers", "method": "POST", "body": body}
        )
    assert caught.value.code == "password_field"
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["wordpress_api_write", "wordpress_api_delete"])
async def test_generic_writes_refuse_short_password_params(
    fake_wordpress: Callable[[Any], Any], tool: str
) -> None:
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool]("/wc/v3/customers/3", params={"pwd": "x"})
    assert caught.value.code == "password_field"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_keys_merely_containing_pass_are_allowed(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    """Only the exact short names count: `passive`, `bypass` or `compass` are ordinary fields."""
    fake = fake_wordpress(client)
    fake.on("POST", "/wc/v3/products", {"id": 1})
    await generic.wordpress_api_write(
        {
            "path": "/wc/v3/products",
            "method": "POST",
            "body": {"passive": 1, "bypass": True, "meta": {"compass": "n", "pwd_hint": "x"}},
        }
    )
    assert len(fake.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["wordpress_api_write", "wordpress_api_delete"])
async def test_generic_writes_refuse_password_params(
    fake_wordpress: Callable[[Any], Any], tool: str
) -> None:
    """WordPress merges query params into the request, so a password could ride there."""
    fake = fake_wordpress(client)
    with pytest.raises(client.WordPressError) as caught:
        await _HANDLERS[tool]("/wc/v3/customers/3", params={"Password": "x"})
    assert caught.value.code == "password_field"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_password_values_without_password_keys_pass(
    fake_wordpress: Callable[[Any], Any],
) -> None:
    fake = fake_wordpress(client)
    fake.on("POST", "/wc/v3/products", {"id": 1})
    await generic.wordpress_api_write(
        {"path": "/wc/v3/products", "method": "POST", "body": {"name": "password reset kit"}}
    )
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_batch_is_refused_by_api_write_before_any_request(
    wire: list[httpx.Request],
) -> None:
    with pytest.raises(client.WordPressError, match="wordpress_api_write") as caught:
        await generic.wordpress_api_write(
            {
                "path": "/batch/v1",
                "method": "POST",
                "body": {"requests": [{"method": "DELETE", "path": "/wp/v2/posts/1"}]},
            }
        )
    assert caught.value.code == "blocked_route"
    assert wire == []


@pytest.mark.asyncio
async def test_api_get_list_params_reach_the_wire_as_arrays(wire: list[httpx.Request]) -> None:
    await generic.wordpress_api_get({"path": "/wp/v2/posts", "params": {"include": [1, 2, 3]}})
    assert wire[-1].url.params.get_list("include[]") == ["1", "2", "3"]
