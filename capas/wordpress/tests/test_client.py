from __future__ import annotations

import base64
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

from mcp_bridge import client  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

USER = "ana"
PASSWORD = "abcd efgh"
TOKEN = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
SITE = "https://blog.example.org"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(client.URL_ENV, SITE + "/")
    monkeypatch.setenv(client.USER_ENV, USER)
    monkeypatch.setenv(client.PASSWORD_ENV, PASSWORD)
    monkeypatch.setattr(client, "_root", None)


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Serve the API root index, then hand every other request to `handler`."""
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/wp-json/" and not request.url.query:
            return httpx.Response(200, json={"name": "Blog", "namespaces": ["wp/v2"]})
        result: httpx.Response = handler(request)
        return result

    monkeypatch.setattr(client, "transport", httpx.MockTransport(wrapped))
    return seen


def _api(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in seen if r.url.path != "/wp-json/"]


@pytest.mark.asyncio
async def test_basic_auth_header_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={"id": 1, "name": "Ana"}))
    page = await client.request("GET", "/wp/v2/users/me")
    assert page.data == {"id": 1, "name": "Ana"}
    request = _api(seen)[0]
    assert str(request.url) == f"{SITE}/wp-json/wp/v2/users/me"
    assert request.headers["Authorization"] == f"Basic {TOKEN}"
    assert PASSWORD not in str(request.url)
    assert TOKEN not in str(request.url)


@pytest.mark.asyncio
async def test_root_is_discovered_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json=[]))
    await client.request("GET", "/wp/v2/posts")
    await client.request("GET", "/wp/v2/pages")
    assert [r.url.path for r in seen].count("/wp-json/") == 1


@pytest.mark.asyncio
async def test_root_falls_back_to_rest_route(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/wp-json/":
            return httpx.Response(404, text="<html>Not Found</html>")
        return httpx.Response(200, json={"id": 1})

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    await client.request("GET", "/wp/v2/users/me", params={"context": "edit"})
    request = seen[-1]
    assert request.url.path == "/"
    assert request.url.params["rest_route"] == "/wp/v2/users/me"
    assert request.url.params["context"] == "edit"
    assert str(request.url).startswith(f"{SITE}/?")


@pytest.mark.asyncio
async def test_root_falls_back_when_the_index_is_not_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/wp-json/":
            return httpx.Response(200, text="<html>theme page</html>")
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    await client.request("GET", "/wp/v2/posts")
    assert seen[-1].url.params["rest_route"] == "/wp/v2/posts"


@pytest.mark.asyncio
async def test_plain_http_refused_for_real_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    monkeypatch.setenv(client.URL_ENV, "http://example.com")
    with pytest.raises(client.WordPressError, match="https"):
        await client.request("GET", "/wp/v2/users/me")
    assert seen == []

    monkeypatch.setenv(client.URL_ENV, "http://localhost:8080")
    await client.request("GET", "/wp/v2/users/me")
    assert str(_api(seen)[0].url) == "http://localhost:8080/wp-json/wp/v2/users/me"


@pytest.mark.asyncio
async def test_missing_configuration_says_what_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(client.PASSWORD_ENV)
    with pytest.raises(client.WordPressError, match="WP_APP_PASSWORD is not set"):
        await client.request("GET", "/wp/v2/users/me")


@pytest.mark.asyncio
async def test_pagination_headers_become_page_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        lambda r: httpx.Response(
            200, json=[{"id": 1}], headers={"X-WP-Total": "42", "X-WP-TotalPages": "5"}
        ),
    )
    page = await client.request("GET", "/wp/v2/posts", params={"per_page": 10})
    assert (page.total, page.total_pages) == (42, 5)

    _serve(monkeypatch, lambda r: httpx.Response(200, json={"id": 1}))
    page = await client.request("GET", "/wp/v2/posts/1")
    assert (page.total, page.total_pages) == (None, None)


@pytest.mark.asyncio
async def test_wordpress_error_is_readable_and_secret_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(
        monkeypatch,
        lambda r: httpx.Response(
            401,
            json={
                "code": "incorrect_password",
                "message": f"The password {PASSWORD} ({TOKEN}) you entered is incorrect.",
                "data": {"status": 401},
            },
        ),
    )
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/users/me")
    text = str(caught.value)
    assert "incorrect_password" in text
    assert "401" in text
    assert PASSWORD not in text
    assert TOKEN not in text
    assert caught.value.code == "incorrect_password"
    assert caught.value.status == 401


@pytest.mark.asyncio
async def test_network_errors_are_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    def leaky(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with Basic {TOKEN} / {PASSWORD}", request=request)

    _serve(monkeypatch, leaky)
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/users/me")
    text = str(caught.value)
    assert "not reachable" in text
    assert PASSWORD not in text
    assert TOKEN not in text


@pytest.mark.asyncio
async def test_a_timeout_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    _serve(monkeypatch, slow)
    with pytest.raises(client.WordPressError, match="timed out"):
        await client.request("GET", "/wp/v2/users/me")


@pytest.mark.asyncio
async def test_results_are_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, lambda r: httpx.Response(200, json={"id": 1, "api_key": "k"}))
    page = await client.request("GET", "/wc/v3/settings")
    assert page.data == {"id": 1, "api_key": "[redacted]"}


@pytest.mark.asyncio
async def test_caller_headers_cannot_replace_the_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request(
            "POST", "/wp/v2/posts", json={"title": "x"}, headers={"authorization": "Basic other"}
        )
    assert caught.value.code == "forbidden_header"
    assert _api(seen) == []
    await client.request(
        "POST",
        "/wp/v2/media",
        files={"file": ("a.png", b"x", "image/png")},
        headers={"content-disposition": 'attachment; filename="a.png"'},
    )
    request = _api(seen)[0]
    assert request.headers["Authorization"] == f"Basic {TOKEN}"
    assert request.headers["Content-Disposition"] == 'attachment; filename="a.png"'


@pytest.mark.parametrize(
    "path",
    [
        "wp/v2/posts",
        "/../x",
        "/wp/v2/../../x",
        "//evil.example/x",
        "/x?y=http://a",
        "\\x",
        "/wp/v2\\posts",
        "/wp/v2/%2e%2e/x",
        "",
    ],
)
def test_safe_path_rejects(path: str) -> None:
    with pytest.raises(client.WordPressError):
        client.safe_path(path)


def test_safe_path_accepts_ordinary_routes() -> None:
    assert client.safe_path("/wp/v2/posts/12") == "/wp/v2/posts/12"
    assert client.safe_path("/wp/v2/plugins/akismet/akismet") == "/wp/v2/plugins/akismet/akismet"


@pytest.mark.parametrize(
    "path",
    [
        "/wp/v2/users/me/application-passwords",
        "/wp/v2/users/3/application-passwords/uuid",
        "/WP/V2/Users/3/Application-Passwords",
        "/wp/v2/users/3/application%2Dpasswords",
        "/wp/v2/plugin-editor",
        "/x/v1/theme-editor/save",
        "/wp/v2/plugins/akismet/akismet/files",
        "/wp/v2/themes/twentytwentyfour/files/style.css",
    ],
)
@pytest.mark.asyncio
async def test_blocked_routes(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        client.safe_path(path)
    assert caught.value.code == "blocked_route"
    with pytest.raises(client.WordPressError) as caught2:
        await client.request("GET", path)
    assert caught2.value.code == "blocked_route"
    assert seen == []


def test_a_plugin_named_like_files_is_not_blocked() -> None:
    path = "/wp/v2/plugins/files-manager/files-manager"
    assert client.safe_path(path) == path


def test_redact_nested() -> None:
    value = {"a": {"consumer_secret": "x", "list": [{"api_key": "y"}]}, "title": "ok"}
    assert client.redact(value) == {
        "a": {"consumer_secret": "[redacted]", "list": [{"api_key": "[redacted]"}]},
        "title": "ok",
    }


@pytest.mark.parametrize(
    "key",
    ["password", "User_Password", "secret", "access_token", "consumer_key", "private_key"],
)
def test_redact_covers_every_marker(key: str) -> None:
    assert client.redact({key: {"deep": 1}}) == {key: "[redacted]"}


@pytest.mark.parametrize(
    "key",
    [
        "passwd",
        "smtp_pass",
        "pass",
        "PWD",
        "db-pwd",
        "passphrase",
        "api_signature",
        "sandbox_api_signature",
        "credentials",
        "oauth.credential",
        "auth_salt",
        "nonceSalt",
        "authToken",
        "refresh_tokens",
        "license_key",
        "licence_key",
        "LicenseKey",
        "auth_key",
        "encryption-key",
        "client_key",
        "access_key",
        "apiKey",
        "secret_key",
        "webhook_secret",
        "smtppassword",
        "userpassword",
        "clientsecret",
        "webhooksecret",
        "accesstoken",
        "refreshtoken",
        "authtoken",
        "secretkey",
        "apikey",
        "APIKEY",
        "privatekey",
        "licensekey",
    ],
)
def test_redact_matches_secret_tokens(key: str) -> None:
    assert client.redact({key: "s3cr3t"}) == {key: "[redacted]"}


@pytest.mark.parametrize(
    "key",
    [
        "key",
        "meta_key",
        "slug",
        "id",
        "keys",
        "passive",
        "bypass",
        "compass",
        "keyword",
        "tokenizer",
        "author_name",
        "sort_key",
        "hotkey",
    ],
)
def test_redact_keeps_ordinary_keys(key: str) -> None:
    assert client.redact({key: "value"}) == {key: "value"}


def test_redact_hides_the_value_of_a_secret_named_setting() -> None:
    """WooCommerce settings and options name the field in `id`/`key`/`name`/`slug`
    and carry it in `value`, where a key match cannot see the name."""
    gateway = {
        "id": "ppec_paypal",
        "settings": {
            "api_signature": {"id": "api_signature", "value": "SIG", "label": "API signature"},
            "api_username": {"id": "api_username", "value": "merchant"},
            "title": {"id": "title", "value": "PayPal"},
        },
    }
    # /wc/v3/settings/<group> lists settings as {id, label, value} entries.
    options = [
        {"id": "api_signature", "label": "API signature", "value": "SIG"},
        {"key": "smtp_pass", "value": "pw"},
        {"name": "license_key", "value": "LK"},
        {"slug": "stripe_secret_key", "value": "sk_live"},
        {"key": "meta_key", "value": "keep"},
        {"id": 3, "value": "keep"},
    ]
    shaped = client.redact({"gateway": gateway, "options": options})
    settings = shaped["gateway"]["settings"]
    # Keyed by the setting's id, the key match already hides the whole entry.
    assert settings["api_signature"] == "[redacted]"
    assert settings["api_username"]["value"] == "merchant"
    assert settings["title"]["value"] == "PayPal"
    assert shaped["options"][0]["label"] == "API signature"
    assert [o["value"] for o in shaped["options"]] == [
        "[redacted]",
        "[redacted]",
        "[redacted]",
        "[redacted]",
        "keep",
        "keep",
    ]
    assert shaped["gateway"]["id"] == "ppec_paypal"


def _fallback(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/wp-json/":
            return httpx.Response(404, text="nope")
        seen.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    return seen


ROUTE_KEYS = ["rest_route", "rest.route", "rest route", "rest_route[]", "rest[route", " rest_route"]


@pytest.mark.parametrize("key", ROUTE_KEYS)
@pytest.mark.parametrize("mode", ["pretty", "fallback"])
@pytest.mark.asyncio
async def test_a_rest_route_param_cannot_retarget_the_request(
    monkeypatch: pytest.MonkeyPatch, key: str, mode: str
) -> None:
    if mode == "pretty":
        seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    else:
        seen = _fallback(monkeypatch)
    blocked = "/wp/v2/users/me/application-passwords"
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/posts", params={key: blocked})
    assert caught.value.code == "forbidden_param"
    assert seen == []


@pytest.mark.asyncio
async def test_a_rest_route_form_field_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request(
            "POST",
            "/wp/v2/media",
            files={"file": ("a.png", b"x", "image/png")},
            json={"rest_route": "/wp/v2/users/me/application-passwords"},
        )
    assert caught.value.code == "forbidden_param"
    assert seen == []


@pytest.mark.asyncio
async def test_the_checked_route_wins_in_fallback_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fallback(monkeypatch)
    await client.request("GET", "/wp/v2/posts", params={"search": "x"})
    assert seen[0].url.params.get_list("rest_route") == ["/wp/v2/posts"]
    assert seen[0].url.params["search"] == "x"


@pytest.mark.parametrize("key", ["_method", "_METHOD", "_method[]", " _method"])
@pytest.mark.asyncio
async def test_a_method_override_param_is_refused(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/posts/1", params={key: "DELETE"})
    assert caught.value.code == "forbidden_param"
    with pytest.raises(client.WordPressError):
        await client.request(
            "POST",
            "/wp/v2/media",
            files={"file": ("a.png", b"x", "image/png")},
            json={key: "DELETE"},
        )
    assert seen == []


@pytest.mark.parametrize(
    "header",
    ["X-HTTP-Method-Override", "x-http-method-override", "X-HTTP-Method", "X-Method-Override"],
)
@pytest.mark.asyncio
async def test_a_method_override_header_is_refused(
    monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/posts/1", headers={header: "DELETE"})
    assert caught.value.code == "forbidden_header"
    assert seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/wp/v2/users/me/./application-passwords",
        "/wp/v2/users/me/%2e/application-passwords",
        "/wp/v2/users/me/%2E/application-passwords",
        "/wp/v2/users/me/%252e/application-passwords",
        "/wp/v2/./posts",
        "/wp/v2/posts/.",
        "/wp/v2//users/me/application-passwords",
        "/wp/v2/users/me/application-passwords%252F",
    ],
)
def test_dot_segments_and_unnormalised_paths_are_refused(path: str) -> None:
    with pytest.raises(client.WordPressError):
        client.safe_path(path)


def test_double_encoded_blocked_route_is_blocked() -> None:
    with pytest.raises(client.WordPressError) as caught:
        client.safe_path("/wp/v2/users/me/application%252Dpasswords")
    assert caught.value.code == "blocked_route"


def test_a_trailing_slash_and_dotted_names_are_still_fine() -> None:
    assert client.safe_path("/wp/v2/posts/") == "/wp/v2/posts/"
    assert client.safe_path("/wp/v2/media/my.file") == "/wp/v2/media/my.file"


@pytest.mark.asyncio
async def test_json_that_cannot_go_with_files_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError):
        await client.request(
            "POST", "/wp/v2/media", files={"file": ("a.png", b"x", "image/png")}, json=[1]
        )


@pytest.mark.asyncio
async def test_a_server_error_during_discovery_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([httpx.Response(503, text="<html>maintenance</html>")])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/wp-json/":
            return next(answers, httpx.Response(200, json={"name": "Blog"}))
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    await client.request("GET", "/wp/v2/posts")
    assert client._root is None
    await client.request("GET", "/wp/v2/posts")
    assert client._root == f"{SITE}/wp-json"


def test_url_errors_do_not_echo_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(client.URL_ENV, "http://ana:hunter2@example.com")
    with pytest.raises(client.WordPressError) as caught:
        client.site_url()
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize(
    "path",
    [
        "/%2Fwp/v2/users/me/application-passwords",
        "/%2fwp/v2/users/me/application-passwords",
        "/%252Fwp/v2/users/me/application-passwords",
        "/%25252fwp/v2/users/me/application-passwords",
        "//wp/v2/users/me/application-passwords",
        "/wp/v2/posts%2F1",
    ],
)
@pytest.mark.asyncio
async def test_encoded_slashes_and_empty_segments_are_refused(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError):
        client.safe_path(path)
    with pytest.raises(client.WordPressError):
        await client.request("GET", path)
    assert seen == []


@pytest.mark.parametrize(
    "key",
    ["rest_route\x00x", "rest.route", "_method\x00", "rest_routeX", "_methodx", "x\x7f", "a\nb"],
)
@pytest.mark.asyncio
async def test_param_names_php_would_misread_are_refused(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/posts", params={key: "x"})
    assert caught.value.code == "forbidden_param"
    with pytest.raises(client.WordPressError):
        await client.request(
            "POST", "/wp/v2/media", files={"file": ("a.png", b"x", "image/png")}, json={key: "x"}
        )
    assert seen == []


@pytest.mark.parametrize(
    "header", ["X_HTTP_Method_Override", "X-Foo", "Host", "Accept", "Content-Disposition\x00"]
)
@pytest.mark.asyncio
async def test_only_allowlisted_headers_pass(monkeypatch: pytest.MonkeyPatch, header: str) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("GET", "/wp/v2/posts", headers={header: "x"})
    assert caught.value.code == "forbidden_header"
    assert seen == []


@pytest.mark.asyncio
async def test_allowlisted_headers_pass_in_any_case(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    await client.request(
        "POST",
        "/wp/v2/media",
        content=b"\x89PNG",
        headers={"CONTENT-TYPE": "image/png", "content-disposition": "attachment; filename=a.png"},
    )
    request = _api(seen)[0]
    assert request.headers["Content-Type"] == "image/png"
    assert request.content == b"\x89PNG"


@pytest.mark.parametrize("content_type", ["application/json", "image/png", "text/plain"])
@pytest.mark.asyncio
async def test_json_with_a_caller_content_type_is_refused(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request(
            "POST", "/wp/v2/posts", json={"title": "x"}, headers={"Content-Type": content_type}
        )
    assert caught.value.code == "forbidden_header"
    assert seen == []


@pytest.mark.asyncio
async def test_a_content_type_without_a_raw_body_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    for body in ({}, {"files": {"file": ("a.png", b"x", "image/png")}}):
        with pytest.raises(client.WordPressError) as caught:
            await client.request(
                "POST", "/wp/v2/media", headers={"Content-Type": "image/png"}, **body
            )
        assert caught.value.code == "forbidden_header"
    assert seen == []


@pytest.mark.parametrize(
    "content_type",
    [
        "application/x-www-form-urlencoded",
        "Application/X-WWW-Form-Urlencoded; charset=utf-8",
        "multipart/form-data; boundary=x",
        "MULTIPART/mixed",
        " multipart/form-data",
    ],
)
@pytest.mark.asyncio
async def test_a_raw_body_with_a_form_content_type_is_refused(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request(
            "POST",
            "/wp/v2/media",
            content=b"rest_route=/wp/v2/users/me/application-passwords",
            headers={"Content-Type": content_type},
        )
    assert caught.value.code == "forbidden_header"
    with pytest.raises(client.WordPressError):
        await client.request(
            "POST", "/wp/v2/media", files={"file": ("a.txt", b"rest_route=x", content_type)}
        )
    assert seen == []


@pytest.mark.parametrize("key", ["rest_route", "rest.route", "_method"])
@pytest.mark.asyncio
async def test_a_json_body_with_a_route_or_verb_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("POST", "/wp/v2/posts", json={key: "/wp/v2/users/me"})
    assert caught.value.code == "forbidden_param"
    assert seen == []


@pytest.mark.asyncio
async def test_bodies_are_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("POST", "/wp/v2/media", json={"title": "x"}, content=b"x")
    assert caught.value.code == "bad_body"
    assert seen == []


@pytest.mark.asyncio
async def test_json_is_sent_as_application_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    await client.request("POST", "/wp/v2/posts", json={"title": "x"})
    assert _api(seen)[0].headers["Content-Type"] == "application/json"


# --- list params and batch ------------------------------------------------------


@pytest.mark.asyncio
async def test_list_params_are_sent_as_php_arrays(monkeypatch: pytest.MonkeyPatch) -> None:
    """PHP keeps only the last of repeated `key=` values; `key[]=` makes an array."""
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json=[]))
    await client.request(
        "GET", "/wp/v2/posts", params={"include": [1, 2, 3], "tags[]": [4, 5], "per_page": 10}
    )
    url = _api(seen)[0].url
    assert url.params.get_list("include[]") == ["1", "2", "3"]
    assert url.params.get_list("tags[]") == ["4", "5"]
    assert "include" not in url.params
    assert "tags[][]" not in url.params
    assert url.params["per_page"] == "10"
    assert b"include%5B%5D=1&include%5B%5D=2&include%5B%5D=3" in url.raw_path


@pytest.mark.asyncio
async def test_list_params_are_php_arrays_in_rest_route_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/wp-json/":
            return httpx.Response(404, text="<html>Not Found</html>")
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "transport", httpx.MockTransport(handler))
    await client.request("GET", "/wp/v2/posts", params={"include": [1, 2], "status": "draft"})
    url = seen[-1].url
    assert url.path == "/"
    assert url.params.get_list("rest_route") == ["/wp/v2/posts"]
    assert url.params.get_list("include[]") == ["1", "2"]
    assert "include" not in url.params
    assert url.params["status"] == "draft"


@pytest.mark.parametrize(
    "path", ["/batch/v1", "/batch", "/batch/", "/BATCH/v1", "/batch/v2/x", "/batch%2Dx/../v1"]
)
@pytest.mark.asyncio
async def test_batch_route_is_blocked(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(client.WordPressError) as caught:
        await client.request("POST", path, json={"requests": []})
    assert caught.value.code in {"blocked_route", "bad_path"}
    if path != "/batch%2Dx/../v1":
        assert caught.value.code == "blocked_route"
    assert seen == []


def test_routes_merely_starting_with_batch_are_not_blocked() -> None:
    assert client.safe_path("/batches/v1") == "/batches/v1"
    assert client.safe_path("/wc/v3/products/batch") == "/wc/v3/products/batch"
